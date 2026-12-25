"""Calls with side effects outside a document's revisions: an export, a render, a save to a path.

Two rules, both from the 2026-11-12 audit (Phase 3.2 / 7.3):

- once(): a call that carries the host's idempotency key (`_meta["ai.opencode/idempotencyKey"]`) runs at most once.
  The same key with the same arguments returns the first result (`idempotent_replay: true`); with other arguments it
  is refused (the caller reused a key); while the first is still running a second is refused as in progress; after a
  crash it is refused as unknown unless the caller can show nothing happened.
- guarded_output(): a write to a path never replaces a file it did not make itself unless the caller says
  overwrite=true; whatever it replaces is copied to the capability's state first (the compensation), and the new file
  appears only complete (written next to it, then renamed). A failure leaves the old file as it was.
"""
from __future__ import annotations

import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .mcp_stdio import ToolError
from .store import Idempotency, atomic_write_json, canonical, file_lock, read_json, sha256_bytes, sha256_file


def idempotent_verdict(verdict: str, prior: dict | None, *, what: str) -> dict | None:
    """The answer for a verdict that does not run the call: the first result for "replay", a refusal for "reused" and
    "in_progress". None means run (or, for "stale", decide)."""
    if verdict == "replay":
        return {**(prior.get("result") or {}), "idempotent_replay": True}
    if verdict == "reused":
        raise ToolError("IDEMPOTENCY_KEY_REUSED",
                        f"This idempotency key belongs to an earlier {prior.get('tool')} call with other arguments; nothing was done.",
                        fault="caller", next_action="Make a new call (a new key) for a different change.")
    if verdict == "in_progress":
        raise ToolError("CALL_IN_PROGRESS", f"The same call is still running ({what}); nothing was started twice.",
                        fault="state", next_action="Wait for it, then read the result or the history.")
    return None


def once(idem: Idempotency, ctx, tool: str, args: dict, run, *, what: str, rev=None):
    """Run `run()` at most once per idempotency key; see the module note. `rev` is the revision of what the call reads:
    Core gives an identical call the same key, so the same key at another revision is a new action (the document
    changed since), not a retry, and runs."""
    key = ctx.idempotency_key if ctx is not None else None
    digest = sha256_bytes(canonical(args))
    verdict, prior = idem.begin(key, tool, digest, rev=rev)
    if verdict == "replay" and rev is not None and prior.get("rev") != rev:
        idem.take_over(key, tool, digest, rev=rev)
        verdict = "run"
    replay = idempotent_verdict(verdict, prior, what=what)
    if replay is not None:
        return replay
    if verdict == "stale":
        raise ToolError("OPERATION_OUTCOME_UNKNOWN",
                        f"This {tool} call started earlier and its process died before it finished ({what}).",
                        fault="state", next_action="Check the output (its hash) before a new call.")
    try:
        out = run()
    except ToolError as e:
        idem.fail(key, {"code": e.code, "message": e.message})
        raise
    except Exception as e:  # noqa: BLE001 - recorded, then reported by the server
        idem.fail(key, {"code": type(e).__name__, "message": str(e)[:400]})
        raise
    structured = out.structured if hasattr(out, "structured") else out
    if isinstance(structured, dict):
        idem.finish(key, structured)
    return out


class Outputs:
    """Files this capability wrote, by real path and sha256: what it may replace without being told to."""

    def __init__(self, state: Path):
        self.path = Path(state) / "outputs.json"
        self.backups = Path(state) / "replaced"

    def _read(self) -> dict:
        return read_json(self.path) or {}

    def ours(self, target: str) -> bool:
        rec = self._read().get(os.path.realpath(target))
        return bool(rec) and os.path.exists(target) and sha256_file(target) == rec.get("sha256")

    def record(self, target: str, digest: str, tool: str) -> None:
        with file_lock(self.path.with_suffix(".lock"), timeout=10):
            d = self._read()
            d[os.path.realpath(target)] = {"sha256": digest, "tool": tool, "ts": time.time()}
            atomic_write_json(self.path, d)

    def keep(self, target: str) -> dict:
        """Copy the file about to be replaced into the state (content-addressed), so it can be put back."""
        digest = sha256_file(target)
        self.backups.mkdir(parents=True, exist_ok=True)
        kept = self.backups / (digest + Path(target).suffix)
        if not kept.exists():
            shutil.copy2(target, kept)
        return {"replaced": target, "replaced_sha256": digest, "kept_at": str(kept)}


@contextmanager
def guarded_output(outputs: Outputs, target: str, *, overwrite: bool, tool: str):
    """Yield a temporary path next to `target` (same suffix) to write; on success it becomes `target`."""
    exists = os.path.lexists(target)
    if exists and not os.path.isfile(target):
        raise ToolError("OUTPUT_NOT_A_FILE", f"{target} exists and is not a regular file; nothing was written.", fault="caller",
                        next_action="Choose another output path.")
    if exists and not overwrite and not outputs.ours(target):
        raise ToolError("OUTPUT_EXISTS", f"{target} already exists and was not written by {tool}; nothing was written.",
                        fault="caller", next_action="Choose another output path, or pass overwrite=true to replace it "
                                                    "(the old file is kept in the capability's state).")
    p = Path(target)
    p.parent.mkdir(parents=True, exist_ok=True)     # "GIMP wrote nothing", said of a folder not there yet, sent the model looking (2026-12-23)
    tmp = p.with_name(f".{p.stem}.part-{uuid.uuid4().hex[:8]}{p.suffix}")
    info: dict = {}
    try:
        yield tmp, info
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise ToolError("OUTPUT_EMPTY", f"{tool} produced no output for {target}; the old file is unchanged.",
                            fault="capability")
        if exists:
            info.update(outputs.keep(target))
        os.replace(tmp, target)
        info["sha256"] = sha256_file(target)
        outputs.record(target, info["sha256"], tool)
    finally:
        if tmp.exists():
            tmp.unlink()
