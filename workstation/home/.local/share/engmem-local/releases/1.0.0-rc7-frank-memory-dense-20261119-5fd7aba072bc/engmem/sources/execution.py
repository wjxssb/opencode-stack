"""What Core's own records state about a tool call, read-only: the step from its execution journal, the HEAD and file hashes from a file checkpoint, the
snapshot from an assistant row, the version from the session row. Absent stays absent: a step id could be derived from session and call, and a HEAD could be asked of git
now, and either would claim what no source recorded.

A Core snapshot (`assistant.snapshot`) is not a git HEAD. It names a tree in Core's own repository under <data>/snapshot, so it is kept as what it is. A session row's version is the
Core that created the session, which may not be the one that ran this call: core_version_from says which it is. A journal segment's version is the one that ran it.

Nothing here writes, and any failure costs the origin, never the capture.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import stat

SEGMENT = re.compile(r"^journal-(.+)\.(?:jsonl|sealed)$")
TREE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
# Bounds. Steps are only what a sync is about to look up, and the store keeps what was found. The journal is small today (225 steps in its first day), so these are
# for what it may become: a hit that has fallen out of the index is an origin not stated.
MAX_STEPS = 20_000
MAX_CHECKPOINTS = 20_000
MAX_READ_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_CHECKPOINT_BYTES = 1024 * 1024
FILES_PER_ORIGIN = 8
REPOS_PER_ORIGIN = 3


def canonical(value):
    """Core's eventHash input (execution/journal.ts `canonical`): sorted keys; everything else as JSON.stringify writes it."""
    if isinstance(value, list):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + canonical(value[k]) for k in sorted(value)) + "}"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _open_regular(path, *, maximum):
    """Bytes of a regular file that is not a symlink, or None. It may be anything: a FIFO must not hang a capture."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            return None
        return stream.read(maximum + 1)


def _file_entries(entries):
    """Paths with what is known of the version a call left, in order. A file whose bytes were never hashed (file-stat, file-held) states no version."""
    out = []
    for path, sha, gone, *rest in entries:
        if not isinstance(path, str) or not path:
            continue
        size = rest[0] if rest else None
        if gone:
            out.append({"path": path, "absent": True})
        elif isinstance(sha, str) and SHA256.fullmatch(sha):
            # The size core measured with that hash, when it says: with the hash, what a later step compares a file by.
            out.append({"path": path, "sha256": sha, **({"bytes": size} if type(size) is int and size >= 0 else {})})
    return out


class StepIndex:
    """(session, call) -> step, from the journal segments as they grow. Segments are followed by offset and held to their hash chain: past a break, nothing more of
    that segment is believed."""

    def __init__(self, directory, *, max_steps=MAX_STEPS):
        self.directory = Path(directory)
        self.max_steps = max_steps
        self._segments = {}
        self._steps = OrderedDict()
        self._calls = OrderedDict()
        self.broken = 0

    def refresh(self):
        try:
            names = sorted(entry.name for entry in os.scandir(self.directory) if entry.is_file(follow_symlinks=False))
        except OSError:
            return
        for name in names:
            found = SEGMENT.match(name)
            if found:
                self._read(name, found[1])

    def _read(self, name, identity):
        state = self._segments.setdefault(identity, {"offset": 0, "prev": "", "broken": False})
        if state["broken"]:
            return
        try:
            fd = os.open(self.directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= state["offset"]:
                return
            stream.seek(state["offset"])
            held = stream.read(MAX_READ_BYTES)
        # Only whole lines: a writer's last line may be on its way.
        end = held.rfind(b"\n") + 1
        for raw in held[:end].splitlines():
            state["offset"] += len(raw) + 1
            if not self._line(raw, state):
                state["broken"] = True
                self.broken += 1
                return

    def _line(self, raw, state):
        if len(raw) > MAX_LINE_BYTES:
            return False
        try:
            event = json.loads(raw)
            said = event.pop("hash")
            if event.get("prev") != state["prev"] or hashlib.sha256(canonical(event).encode()).hexdigest() != said:
                return False
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
        state["prev"] = said
        self._note(event)
        return True

    def _note(self, event):
        step = event.get("step_id")
        if not isinstance(step, str) or not step:
            return
        held = self._steps.get(step)
        if held is None:
            if not (isinstance(event.get("session_id"), str) and isinstance(event.get("call_id"), str)):
                return
            held = self._steps[step] = {"step_id": step, "session_id": event["session_id"], "message_id": event.get("message_id"), "call_id": event["call_id"]}
            for key in ("parent_step_id", "tool", "core_version"):
                if isinstance(event.get(key), str) and event[key]:
                    held[key] = event[key]
            self._calls[(event["session_id"], event["call_id"])] = step
            while len(self._steps) > self.max_steps:
                self._forget(self._steps.popitem(last=False)[1])
        if isinstance(event.get("state"), str):
            held["state"] = event["state"]
        if isinstance(event.get("verified_by"), str):
            held["verified_by"] = event["verified_by"]
        files = _journal_files(event)
        if files:
            held["files"] = (held.get("files") or []) + files

    def _forget(self, step):
        self._calls.pop((step["session_id"], step["call_id"]), None)

    def lookup(self, session_id, message_id, call_id):
        """The step this journal recorded for exactly this session, message and call."""
        step = self._steps.get(self._calls.get((session_id, call_id)))
        return step if step is not None and step.get("message_id") == message_id else None

    def of_call(self, session_id, call_id):
        return self._steps.get(self._calls.get((session_id, call_id)))


def _journal_files(event):
    """A step's own account of the versions it wrote and read (ExecutionArtifacts): written first, since that is what the step left."""
    outputs, inputs = event.get("outputs"), event.get("inputs")
    entries = []
    for output in (outputs.get("files") if isinstance(outputs, dict) else None) or ():
        if isinstance(output, dict):
            entries.append((output.get("path"), output.get("after_sha256"), output.get("change") == "deleted", output.get("bytes")))
    for found in (inputs.get("files") if isinstance(inputs, dict) else None) or ():
        if isinstance(found, dict):
            entries.append((found.get("path"), found.get("sha256"), False, found.get("bytes")))
    return _file_entries(entries)


class CheckpointIndex:
    """(session, message, call) -> what a completed file checkpoint states: the repositories it was in and the hash of each file it left. A directory is read again
    only when its mtime moved, so a sync costs one stat per workspace."""

    def __init__(self, root, *, max_entries=MAX_CHECKPOINTS):
        self.root = Path(root) / "workspaces"
        self.max_entries = max_entries
        self._dirs = {}
        self._entries = OrderedDict()

    def refresh(self):
        try:
            directories = [entry for entry in os.scandir(self.root) if entry.is_dir(follow_symlinks=False)]
        except OSError:
            return
        for directory in directories:
            try:
                moved = directory.stat(follow_symlinks=False).st_mtime_ns
            except OSError:
                continue
            held = self._dirs.get(directory.name)
            if held is not None and held["mtime"] == moved and not held["open"]:
                continue
            self._dirs[directory.name] = self._read(directory.path, moved, held)

    def _read(self, path, moved, held):
        done = held["done"] if held else set()
        unfinished = set()
        try:
            names = [entry for entry in os.scandir(path) if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)]
        except OSError:
            return {"mtime": moved, "done": done, "open": False}
        for entry in names:
            if entry.name in done:
                continue
            state = self._note(entry.path)
            if state == "completed":
                done.add(entry.name)
            elif state == "open":
                unfinished.add(entry.name)
            else:
                done.add(entry.name)
        return {"mtime": moved, "done": done, "open": bool(unfinished)}

    def _note(self, path):
        raw = _open_regular(path, maximum=MAX_CHECKPOINT_BYTES)
        if raw is None:
            return "refused"
        try:
            record = json.loads(raw)
            origin = record["origin"]
            key = (origin["sessionID"], origin["messageID"], origin["callID"])
        except (ValueError, KeyError, TypeError):
            return "refused"
        status = record.get("status")
        if status in ("prepared", "pending", "running"):
            return "open"
        if status != "completed":
            return "refused"
        value = {}
        repos = [{"toplevel": repo["toplevel"], "head": repo["head"], **({"branch": repo["branch"]} if isinstance(repo.get("branch"), str) else {}),
                  "dirty": len(repo.get("dirty") or ())} for repo in record.get("vcs") or ()
                 if isinstance(repo, dict) and isinstance(repo.get("head"), str) and repo["head"] and isinstance(repo.get("toplevel"), str)]
        if repos:
            value["git"] = repos
        files = _file_entries((entry.get("path"), (entry.get("after") or {}).get("sha256") if (entry.get("after") or {}).get("kind") == "file" else None,
                               (entry.get("after") or {}).get("kind") == "absent", (entry.get("after") or {}).get("bytes"))
                              for entry in record.get("entries") or () if isinstance(entry, dict))
        if files:
            value["files"] = files
        held = self._entries.get(key)
        # Real ids repeat across checkpoints written days apart, which cannot be one call's: which it was would be a guess, so this key states nothing.
        self._entries[key] = {"id": record.get("id"), **value} if held is None or held.get("id") == record.get("id") else {"id": None}
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        return "completed"

    def lookup(self, session_id, message_id, call_id):
        found = self._entries.get((session_id, message_id, call_id))
        return found if found and found.get("id") else None


class CodeOrigins:
    def __init__(self, execution_dir, checkpoint_root):
        self.steps = StepIndex(execution_dir)
        self.checkpoints = CheckpointIndex(checkpoint_root)

    @classmethod
    def beside(cls, database):
        """Core's data directory holds the database, its journal and its checkpoints."""
        data = Path(database).parent
        return cls(data / "execution", data / "file-checkpoints")

    def refresh(self):
        self.steps.refresh()
        self.checkpoints.refresh()


def stated_origin(origins, *, session_id, message_id, call_id=None, parent_call_id=None, row_data=None, session=None):
    """Everything a source states of one record. {} when none does: then the record carries no key at all, and is what the previous release wrote."""
    origin = {}
    step = origins.steps.lookup(session_id, message_id, call_id) if origins and call_id else None
    if step:
        origin["step_id"] = step["step_id"]
        if step.get("parent_step_id"):
            origin["parent_step_id"] = step["parent_step_id"]
    elif origins and parent_call_id:
        parent = origins.steps.of_call(session_id, parent_call_id)
        if parent and parent.get("message_id") == message_id:
            origin["parent_step_id"] = parent["step_id"]
    found = origins.checkpoints.lookup(session_id, message_id, call_id) if origins and call_id else None
    if found and found.get("git"):
        origin["git"] = [dict(repo) for repo in found["git"][:REPOS_PER_ORIGIN]]
    files, seen = [], set()
    for entry in [*((step or {}).get("files") or ()), *((found or {}).get("files") or ())]:
        if entry["path"] not in seen:
            seen.add(entry["path"])
            files.append(dict(entry))
    if files:
        origin["files"] = files[:FILES_PER_ORIGIN]
        if len(files) > FILES_PER_ORIGIN:
            origin["files_omitted"] = len(files) - FILES_PER_ORIGIN
    snapshot = (row_data or {}).get("snapshot") if isinstance(row_data, dict) else None
    if isinstance(snapshot, dict):
        kept = {key: snapshot[key] for key in ("start", "end") if isinstance(snapshot.get(key), str) and TREE.fullmatch(snapshot[key])}
        if kept:
            origin["core_snapshot"] = kept
    version = (step or {}).get("core_version")
    if version:
        origin.update(core_version=version, core_version_from="journal")
    elif isinstance(session, dict) and isinstance(session.get("version"), str) and session["version"]:
        origin.update(core_version=session["version"], core_version_from="session_row")
    return origin
