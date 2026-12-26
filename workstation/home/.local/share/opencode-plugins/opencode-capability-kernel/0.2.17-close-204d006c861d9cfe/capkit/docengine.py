"""Document operations shared by every editor capability (GIMP, Kdenlive, and capabilities the agent creates).

A document lives in <state>/docs/<doc>/:
  doc.json         current revision, native file, fingerprint, mode; written last (the commit point)
  rev/<n>.<ext>    the native file after operation n (revision 0 = as opened/created)
  ops.jsonl        hash-chained ledger: one record per operation with goal/task/step, trace ids, before/after hashes
  checkpoints.json named checkpoints pointing to CAS blobs

Every write goes through `mutate()`: control check (a person may hold the GUI) → idempotency → detect edits the
agent did not make (recorded as a 'human' revision) → apply → save revision (commit) → ledger. If the application
dies during an operation, the outcome is reported as lost and the document is reopened at the last committed revision,
so no half-applied state survives and nothing is replayed automatically.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Callable

from .mcp_stdio import CallContext, ToolError
from .effects import idempotent_verdict
from .say import short
from .store import CAS, Idempotency, Ledger, atomic_write_json, canonical, file_lock, read_json, sha256_bytes, sha256_file


class Adapter:
    """What an editor capability supplies."""
    ext = "bin"
    app = "app"

    def save_revision(self, doc: str, path: Path) -> None: ...
    def load_revision(self, doc: str, path: Path) -> None: ...
    def fingerprint(self, doc: str) -> str | None: ...
    def is_open(self, doc: str) -> bool: ...
    def recover(self, doc: str) -> None: ...        # restart the app process (bounded by the breaker)
    def control_mode(self, doc: str) -> dict: ...   # {"mode": "agent"|"human"|"paused"} or {"mode": "agent"} headless

    def refresh(self, doc: str) -> None:            # make in-memory state match the application's current state
        pass


class Breaker:
    """Bounded recovery: at most `limit` application restarts within `window` seconds, then the circuit is open."""

    def __init__(self, path: Path, limit: int = 3, window: float = 600.0):
        self.path, self.limit, self.window = path, limit, window

    def allow(self) -> bool:
        hist = [t for t in (read_json(self.path, []) or []) if t > time.time() - self.window]
        return len(hist) < self.limit

    def record(self) -> None:
        hist = [t for t in (read_json(self.path, []) or []) if t > time.time() - self.window] + [time.time()]
        atomic_write_json(self.path, hist)

    def state(self) -> dict:
        hist = [t for t in (read_json(self.path, []) or []) if t > time.time() - self.window]
        return {"restarts_in_window": len(hist), "limit": self.limit, "window_s": self.window,
                "open": len(hist) >= self.limit}


class DocEngine:
    def __init__(self, state: Path, adapter: Adapter, *, version: str, capability: str, keep_revisions: int = 60):
        self.state = Path(state)
        self.adapter = adapter
        self.version = version
        self.capability = capability
        self.keep = keep_revisions
        self.cas = CAS(self.state / "cas")
        self.idem = Idempotency(self.state / "idempotency")
        self.breaker = Breaker(self.state / "breaker.json")
        # OpenCode starts one server process per workspace location: several processes of this capability may serve the
        # same document. Every write holds the document's lock, and a process that sees a revision it did not write
        # reloads that revision first instead of overwriting it with a stale copy.
        self.seen: dict[str, str] = {}

    # --- paths -----------------------------------------------------------------------------------------------------
    def ddir(self, doc: str) -> Path:
        if not doc or not all(c.isalnum() or c in "-_" for c in doc) or len(doc) > 64:
            raise ToolError("DOC_ID_INVALID", "doc ids are 1-64 letters, digits, - or _")
        return self.state / "docs" / doc

    def meta(self, doc: str) -> dict:
        m = read_json(self.ddir(doc) / "doc.json")
        if not m:
            raise ToolError("DOC_UNKNOWN", f"no document {doc!r}; create or open it first")
        return m

    def ledger(self, doc: str) -> Ledger:
        return Ledger(self.ddir(doc) / "ops.jsonl")

    def rev_path(self, doc: str, n: int) -> Path:
        return self.ddir(doc) / "rev" / f"{n:06d}.{self.adapter.ext}"

    def list_docs(self) -> list[dict]:
        out = []
        for d in sorted((self.state / "docs").glob("*/doc.json")):
            m = read_json(d) or {}
            out.append({k: m.get(k) for k in ("doc", "rev", "head", "native", "mode", "session", "updated")})
        return out

    def taken(self, doc: str) -> ToolError:
        """What a new document under an id that is in use is told, with one that is free: ids are the machine's, not a conversation's, and the
        obvious one of today was often the obvious one of last week (2026-12-25, "shanshui")."""
        m = read_json(self.ddir(doc) / "doc.json") or {}
        stem = re.sub(r"-\d+$", "", doc) or doc
        free = next(name for name in (f"{stem}-{n}" for n in range(2, 100000)) if not self.ddir(name).exists())
        return ToolError("DOC_EXISTS", f"{doc} is an earlier document (rev {m.get('rev')}, last changed "
                         f"{time.strftime('%Y-%m-%d', time.localtime(m.get('updated') or 0))}) and holds work: it was left as it is",
                         next_action=f"for something new use doc {free!r}, which is free; to go on with the earlier one use it as it is", doc=doc, free=free)

    # --- lifecycle -------------------------------------------------------------------------------------------------
    def register(self, doc: str, *, native: str | None, mode: str, session: str, ctx: CallContext, origin: str,
                 extra: dict | None = None) -> dict:
        d = self.ddir(doc)
        if (d / "doc.json").exists():
            raise self.taken(doc)
        if native:
            # one file, one document: two ids on one file keep two histories that overwrite each other
            # (2026-11-08: the video project was managed as demo, demo2 and demo3; the flowchart as fc and fc4)
            real = os.path.realpath(native)
            for other in self.list_docs():
                if other.get("native") and os.path.realpath(other["native"]) == real:
                    raise ToolError("DOC_ALREADY_MANAGED", f"{short(native)} is already open as document {other['doc']!r} (rev {other['rev']})",
                                    next_action=f"use doc {other['doc']!r} (opening it with that id re-attaches)",
                                    doc=other["doc"], path=native)
        (d / "rev").mkdir(parents=True, exist_ok=True)
        p0 = self.rev_path(doc, 0)
        self.adapter.save_revision(doc, p0)
        h = sha256_file(p0)
        m = {"doc": doc, "rev": 0, "head": 0, "native": native, "mode": mode, "session": session,
             "capability": self.capability, "adapter_version": self.version, "created": time.time(),
             "updated": time.time(), "fingerprint": self.adapter.fingerprint(doc), "rev_sha256": {"0": h},
             **(extra or {})}
        atomic_write_json(d / "doc.json", m)
        self.ledger(doc).append(self._record(ctx, doc, origin, {"native": native}, None, h, 0, "COMMITTED", 0))
        return m

    def _record(self, ctx: CallContext | None, doc, op, args, before, after, rev, outcome, ms, **extra):
        c = (args or {}).pop("context", None) if isinstance(args, dict) else None
        return {"op_id": "op_" + uuid.uuid4().hex[:16], "capability": self.capability, "version": self.version,
                "doc": doc, "op": op, "args_sha256": sha256_bytes(canonical(args or {})), "args": _brief(args),
                "goal_id": (c or {}).get("goal_id"), "task_id": (c or {}).get("task_id"),
                "step_id": (c or {}).get("step_id"), "why": ((c or {}).get("why") or "")[:400] or None,
                "session_id": ctx.session_id if ctx else None, "idempotency_key": ctx.idempotency_key if ctx else None,
                **(ctx.trace_ids() if ctx else {"trace_id": None, "parent_span_id": None}),
                "before_sha256": before, "after_sha256": after, "rev": rev, "outcome": outcome, "ms": ms, **extra}

    # --- the write path --------------------------------------------------------------------------------------------
    def lock(self, doc: str):
        return file_lock(self.ddir(doc) / "doc.lock", timeout=120)

    def sync(self, doc: str, m: dict) -> str | None:
        """Before any change, under the document lock: bring this process's view up to date. Whatever another process
        committed is on disk and in doc.json; the adapter re-reads the application's current state, and edits nobody
        committed are then found by the fingerprint check (a person's)."""
        key = f"{m['rev']}:{m['rev_sha256'].get(str(m['rev']))}"
        if self.adapter.is_open(doc):
            self.adapter.refresh(doc)
        changed = self.seen.get(doc) not in (None, key)
        self.seen[doc] = key
        return f"another OpenCode workspace process committed revision {m['rev']}; this one re-read it before changing anything" if changed else None

    def mutate(self, doc: str, op: str, args: dict, ctx: CallContext, apply: Callable[[], dict]) -> dict:
        self.meta(doc)
        with self.lock(doc):
            m = self.meta(doc)
            note = self.sync(doc, m)
            out = self._mutate(doc, op, args, ctx, apply, m)
            self.seen[doc] = f"{out['rev']}:{out['revision_sha256']}" if "revision_sha256" in out else self.seen.get(doc)
            if note:
                out.setdefault("notes", []).insert(0, note)
            return out

    def _mutate(self, doc: str, op: str, args: dict, ctx: CallContext, apply: Callable[[], dict], m: dict) -> dict:
        ctl = self.adapter.control_mode(doc) or {"mode": "agent"}
        if ctl.get("mode") != "agent":
            raise ToolError("HUMAN_IN_CONTROL",
                            f"A person holds this {self.adapter.app} session ({ctl.get('mode')}); nothing was changed.",
                            next_action="Wait and retry later, or continue with read-only tools. The person hands control back "
                                        "with the bar's '交还 Agent' button; the document is re-read before your next change.",
                            control=ctl)
        key = ctx.idempotency_key
        digest = sha256_bytes(canonical({"doc": doc, **args}))
        verdict, prior = self.idem.begin(key, op, digest, rev=m["rev"])
        if verdict == "replay" and (prior.get("result") or {}).get("rev") != m["rev"]:
            # Core gives an identical call the same key. A retry finds the document where the first call left it; a
            # document that moved on since (other edits, undo) means this is the same change made again, on purpose.
            self.idem.take_over(key, op, digest, rev=m["rev"])
            verdict = "run"
        replay = idempotent_verdict(verdict, prior, what=f"document {doc!r} at rev {m['rev']}")
        if replay is not None:
            return replay
        if verdict == "stale":
            # the process that started this call died. The commit point is doc.json: if the document is still at the
            # revision the call started from, nothing was committed and running it now is its only effect.
            if prior.get("rev") != m["rev"]:
                raise ToolError("OPERATION_OUTCOME_UNKNOWN",
                                f"This call started at rev {prior.get('rev')} and its process died; the document is now at rev "
                                f"{m['rev']}, so the change may have been committed.", fault="state",
                                next_action=f"Inspect the document (rev {m['rev']}) and its history before a new call.")
            self.idem.take_over(key, op, digest, rev=m["rev"])
        notes = []
        try:
            if not self.adapter.is_open(doc):
                self._recover(doc, m, notes)
            human = self._absorb_human_edits(doc, m, ctx)
            if human:
                notes.append(human)
            before = m["rev_sha256"].get(str(m["rev"]))
            t0 = time.time()
            try:
                result = apply()
            except AppDied as e:
                self._recover(doc, m, notes)
                rec = self._record(ctx, doc, op, dict(args), before, before, m["rev"], "LOST", int((time.time() - t0) * 1000),
                                   error=str(e))
                self.ledger(doc).append(rec)
                raise ToolError("OPERATION_LOST",
                                f"{self.adapter.app} stopped during {op}; the change was not committed. The document was reopened "
                                f"at the last committed revision {m['rev']}.", next_action="Inspect, then apply the change again.",
                                rev=m["rev"], op_id=rec["op_id"], notes=notes)
            ms = int((time.time() - t0) * 1000)
            n = m["head"] + 1 if m["rev"] == m["head"] else m["rev"] + 1
            # the redo branch goes first: dropping it after writing deleted the new revision's own file whenever it
            # reused a number freed by an undo (2026-11-08: undo → edit → undo said "no revision 3")
            self._drop_redo(doc, m, n)
            path = self.rev_path(doc, n)
            self.adapter.save_revision(doc, path)
            after = sha256_file(path)
            m["rev"] = m["head"] = n
            m["rev_sha256"][str(n)] = after
            m["fingerprint"] = self.adapter.fingerprint(doc)
            m["updated"] = time.time()
            # pruned revisions leave the meta in the same commit; their files go after it (pruning after the commit
            # deleted files the saved meta still listed: undo to them failed, 2026-11-08)
            doomed = self._prune(doc, m)
            atomic_write_json(self.ddir(doc) / "doc.json", m)  # commit point
            for f in doomed:
                f.unlink(missing_ok=True)
            rec = self._record(ctx, doc, op, dict(args), before, after, n, "COMMITTED", ms)
            self.ledger(doc).append(rec)
            out = {"ok": True, "doc": doc, "rev": n, "op_id": rec["op_id"], "revision_file": str(path),
                   "revision_sha256": after, "result": result, **({"notes": notes} if notes else {})}
            self.idem.finish(key, out)
            return out
        except ToolError as e:
            self.idem.fail(key, {"code": e.code, "message": e.message})
            raise
        except Exception as e:
            self.idem.fail(key, {"code": type(e).__name__, "message": str(e)[:400]})
            raise

    def _absorb_human_edits(self, doc: str, m: dict, ctx: CallContext) -> str | None:
        fp = self.adapter.fingerprint(doc)
        if fp is None or m.get("fingerprint") in (None, fp):
            return None
        n = m["head"] + 1 if m["rev"] == m["head"] else m["rev"] + 1
        self._drop_redo(doc, m, n)
        path = self.rev_path(doc, n)
        self.adapter.save_revision(doc, path)
        h = sha256_file(path)
        m["rev"] = m["head"] = n
        m["rev_sha256"][str(n)] = h
        m["fingerprint"] = self.adapter.fingerprint(doc)
        atomic_write_json(self.ddir(doc) / "doc.json", m)
        # who made them is known only while a person holds the GUI; otherwise it may be a person or another program
        # (2026-11-08: the model's own script edited the project file and the revision said "a person")
        try:
            human = (self.adapter.control_mode(doc) or {}).get("mode") == "human"
        except Exception:
            human = False
        op, actor = ("human_edit", "human") if human else ("external_edit", "external")
        self.ledger(doc).append(self._record(ctx, doc, op, {}, None, h, n, "COMMITTED", 0, actor=actor))
        who = "by the person in control of the GUI" if human else "outside these tools (a person in the application, or another program such as file tools)"
        return f"Changes made {who} were found and kept as revision {n} ({op}) before this change. Inspect them."

    def _recover(self, doc: str, m: dict, notes: list) -> None:
        if not self.breaker.allow():
            raise ToolError("APP_UNSTABLE", f"{self.adapter.app} needed {self.breaker.limit} restarts in "
                            f"{int(self.breaker.window)} s; recovery stopped (circuit open).",
                            next_action="Report the failure; inspect the app log; do not retry in a loop.",
                            breaker=self.breaker.state())
        self.breaker.record()
        self.adapter.recover(doc)
        path = self.rev_path(doc, m["rev"])
        want = m["rev_sha256"].get(str(m["rev"]))
        if not path.exists() or (want and sha256_file(path) != want):
            raise ToolError("REVISION_CORRUPT", f"revision {m['rev']} is missing or its hash differs",
                            next_action="Restore a named checkpoint.")
        self.adapter.load_revision(doc, path)
        m["fingerprint"] = self.adapter.fingerprint(doc)
        atomic_write_json(self.ddir(doc) / "doc.json", m)
        notes.append(f"{self.adapter.app} was restarted and the document reopened at revision {m['rev']} "
                     f"(sha256 {str(want)[:12]}).")

    def _drop_redo(self, doc: str, m: dict, n: int) -> None:
        for k in [k for k in m["rev_sha256"] if int(k) >= n]:
            m["rev_sha256"].pop(k, None)
            try:
                self.rev_path(doc, int(k)).unlink()
            except FileNotFoundError:
                pass

    def _prune(self, doc: str, m: dict) -> list:
        """Drop the oldest revisions beyond `keep` (never rev 0 or a checkpointed one) from the meta; returns the files
        to delete once the meta is committed. Entries whose file is already gone are dropped too."""
        keep_cps = {c["rev"] for c in self.checkpoints(doc)}
        doomed = []
        for k in sorted((int(k) for k in m["rev_sha256"]))[:-self.keep]:
            if k not in keep_cps and k != 0:
                m["rev_sha256"].pop(str(k), None)
                doomed.append(self.rev_path(doc, k))
        for k in [k for k in m["rev_sha256"] if not self.rev_path(doc, int(k)).exists() and int(k) != m["rev"]]:
            m["rev_sha256"].pop(k, None)
        m["pruned_below"] = max([m.get("pruned_below", 0)] + [int(f.stem) + 1 for f in doomed])
        return doomed

    # --- undo / redo / checkpoints ---------------------------------------------------------------------------------
    def step(self, doc: str, delta: int, ctx: CallContext) -> dict:
        with self.lock(doc):
            self.sync(doc, self.meta(doc))
            # undo/redo under the idempotency key like any change: a retry after a lost result must not step twice
            m0 = self.meta(doc)
            key = ctx.idempotency_key if ctx is not None else None
            op = "undo" if delta < 0 else "redo"
            digest = sha256_bytes(canonical({"doc": doc, "delta": delta}))
            verdict, prior = self.idem.begin(key, op, digest, rev=m0["rev"])
            if verdict == "replay" and (prior.get("result") or {}).get("rev") != m0["rev"]:
                self.idem.take_over(key, op, digest, rev=m0["rev"])
                verdict = "run"
            replay = idempotent_verdict(verdict, prior, what=f"document {doc!r} at rev {m0['rev']}")
            if replay is not None:
                return replay
            if verdict == "stale":
                if prior.get("rev") != m0["rev"]:
                    raise ToolError("OPERATION_OUTCOME_UNKNOWN", f"This {op} started at rev {prior.get('rev')} and its process "
                                    f"died; the document is now at rev {m0['rev']}.", fault="state",
                                    next_action="Inspect the history before a new call.")
                self.idem.take_over(key, op, digest, rev=m0["rev"])
            try:
                out = self._step(doc, delta, ctx)
            except ToolError as e:
                self.idem.fail(key, {"code": e.code, "message": e.message})
                raise
            self.idem.finish(key, out)
            m = self.meta(doc)
            self.seen[doc] = f"{m['rev']}:{m['rev_sha256'].get(str(m['rev']))}"
            return out

    def _step(self, doc: str, delta: int, ctx: CallContext) -> dict:
        m = self.meta(doc)
        if self.adapter.control_mode(doc).get("mode") != "agent":
            raise ToolError("HUMAN_IN_CONTROL", "A person holds the session; undo/redo not applied.")
        target = m["rev"] + delta
        if str(target) not in m["rev_sha256"] or not self.rev_path(doc, target).exists():
            pruned = 0 < target < m.get("pruned_below", 0)
            raise ToolError("NO_REVISION", f"no revision {target} (current {m['rev']}, head {m['head']})"
                            + (f"; revisions below {m['pruned_below']} were pruned (the newest {self.keep} and checkpointed ones are kept)" if pruned else ""),
                            next_action="restore a checkpoint (history lists them)" if pruned else None)
        notes = []
        if not self.adapter.is_open(doc):
            self._recover(doc, m, notes)
        human = self._absorb_human_edits(doc, m, ctx)
        if human:
            raise ToolError("HUMAN_EDITS_KEPT", human, next_action="Inspect before undoing; the person's edits are now the latest revision.")
        path = self.rev_path(doc, target)
        if sha256_file(path) != m["rev_sha256"][str(target)]:
            raise ToolError("REVISION_CORRUPT", f"revision {target} hash differs")
        self.adapter.load_revision(doc, path)
        before = m["rev_sha256"].get(str(m["rev"]))
        m["rev"] = target
        m["fingerprint"] = self.adapter.fingerprint(doc)
        atomic_write_json(self.ddir(doc) / "doc.json", m)
        self.ledger(doc).append(self._record(ctx, doc, "undo" if delta < 0 else "redo", {}, before,
                                             m["rev_sha256"][str(target)], target, "COMMITTED", 0))
        return {"ok": True, "doc": doc, "rev": target, "head": m["head"], "notes": notes}

    def checkpoints(self, doc: str) -> list[dict]:
        return read_json(self.ddir(doc) / "checkpoints.json", []) or []

    def checkpoint(self, doc: str, label: str, ctx: CallContext, *, extra_files: dict | None = None) -> dict:
        with self.lock(doc):
            self.sync(doc, self.meta(doc))
            return self._checkpoint(doc, label, ctx, extra_files=extra_files)

    def _checkpoint(self, doc: str, label: str, ctx: CallContext, *, extra_files: dict | None = None) -> dict:
        m = self.meta(doc)
        if not self.adapter.is_open(doc):
            raise ToolError("APP_NOT_RUNNING", "the application is not running; open the document first")
        self._absorb_human_edits(doc, m, ctx)
        path = self.rev_path(doc, m["rev"])
        digest = self.cas.put_file(path)
        if digest != m["rev_sha256"][str(m["rev"])]:
            raise ToolError("CHECKPOINT_MISMATCH", "revision file changed while checkpointing")
        files = {}
        for name, p in (extra_files or {}).items():
            files[name] = {"path": str(p), "sha256": self.cas.put_file(p)}
        cp = {"id": "ckpt_" + uuid.uuid4().hex[:12], "label": label[:120], "doc": doc, "rev": m["rev"], "sha256": digest,
              "native": m.get("native"), "adapter_version": self.version, "capability": self.capability,
              "ledger_head": self.ledger(doc).verify().get("head"), "files": files, "ts": time.time(),
              "session_id": ctx.session_id, **ctx.trace_ids()}
        cps = self.checkpoints(doc) + [cp]
        atomic_write_json(self.ddir(doc) / "checkpoints.json", cps)
        if not self.cas.has(digest) or sha256_file(self.cas.path(digest)) != digest:
            raise ToolError("CHECKPOINT_NOT_DURABLE", "the checkpoint blob could not be read back")
        self.ledger(doc).append(self._record(ctx, doc, "checkpoint", {"label": label}, digest, digest, m["rev"],
                                             "COMMITTED", 0, checkpoint=cp["id"]))
        return {**cp, "blob": str(self.cas.path(digest))}

    def restore(self, doc: str, checkpoint_id: str, ctx: CallContext) -> dict:
        m = self.meta(doc)
        cp = next((c for c in self.checkpoints(doc) if c["id"] == checkpoint_id), None)
        if not cp:
            raise ToolError("CHECKPOINT_UNKNOWN", f"{checkpoint_id} is not a checkpoint of {doc}",
                            next_action="List checkpoints with the history tool.")

        def apply():
            # load from a scratch copy: mutate numbers and writes the new revision itself
            path = self.ddir(doc) / f"restore-{checkpoint_id}{self.rev_path(doc, 0).suffix}"
            self.cas.get_to(cp["sha256"], path)
            self.adapter.load_revision(doc, path)
            for name, f in (cp.get("files") or {}).items():
                self.cas.get_to(f["sha256"], f["path"])
            return {"restored": checkpoint_id, "from_rev": cp["rev"], "sha256": cp["sha256"],
                    "files": list((cp.get("files") or {}).keys())}
        return self.mutate(doc, "restore", {"checkpoint": checkpoint_id}, ctx, apply)

    def history(self, doc: str, limit: int = 30) -> dict:
        m = self.meta(doc)
        return {"doc": doc, "rev": m["rev"], "head": m["head"], "checkpoints": self.checkpoints(doc),
                "ops": self.ledger(doc).read(limit), "ledger": self.ledger(doc).verify(), "breaker": self.breaker.state()}

    def forget(self, doc: str) -> None:
        d = self.ddir(doc)
        if d.exists():
            (self.state / "closed").mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(self.state / "closed" / f"{doc}-{int(time.time())}"))


class AppDied(Exception):
    pass


def _brief(args):
    try:
        s = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return None
    return json.loads(s) if len(s) <= 4000 else {"truncated": s[:4000]}
