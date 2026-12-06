"""M29: what a recalled line cites, checked at recall against what its record saw.

A line says `stale_suspect` with a reason when the file is gone, its hash differs, a commit touched it since the HEAD the record saw, the symbol it names is gone, or it was
touched after the record. `current` is said only when a hash the record saw matches. Everything else, including every way this can fail or run out of time, is `not_checked`.
It deletes, demotes and hides nothing, and looks only inside the asking session's directory, never at what the privacy rules exclude.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time

from .privacy import Redactor

PER_LINE = 3
PER_FRAME = 32
ANNOUNCED = 5
MAX_HASH_BYTES = 2 * 1024 * 1024
# A record's time is when its call was asked or ended; what that call wrote lands around it. Worse to miss a change by this than to accuse a line of its own write.
TOUCHED_GRACE_SECONDS = 120
_HEX = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# As Core's file-checkpoint refuses to keep them, beside the policy's own SENSITIVE_PATH.
_ALSO_EXCLUDED = re.compile(r"(?i)(?:^|/)(?:auth\.json|credentials?(?:\.json)?|secrets?|opencode\.jsonc?|service\.json|opencode\.db(?:-wal|-shm)?|preimage|file-checkpoints)(?:/|$)"
                            r"|(?:^|/)(?:\.vault-token|\.my\.cnf|rclone\.conf|credentials\.tfrc\.json|\.envrc)$|/\.config/gh/hosts\.yml$")
# Absolute, with an extension: "/api/session" is a route, "/usr/bin/git" nobody's citation. ASCII on both sides, since Chinese text runs right up to a path.
_PATH = re.compile(r"(?<![A-Za-z0-9_./:~@%$+-])(/(?:[A-Za-z0-9_.@+-]+/)+[A-Za-z0-9_.@+-]*\.[A-Za-z0-9_]{1,10})(?![A-Za-z0-9_/-])")
_PY_FRAME = re.compile(r'File "(/[^"\n]+)", line \d+, in ([A-Za-z_][\w.]*)?')
_JS_FRAME = re.compile(r"\bat (?:async )?([A-Za-z_$][\w$.]*) \((/[^:()\n]+):\d+:\d+\)")


def _not_checked(reason):
    return {"state": "not_checked", "reason": reason}


def _suspect(reason, path):
    return {"state": "stale_suspect", "reason": reason, "path": path}


def _inside(path, root):
    return path == root or path.startswith(root + os.sep)


def _excluded(path):
    return bool(Redactor.sensitive_paths(path)) or bool(_ALSO_EXCLUDED.search(path))


def _read(path):
    """Bytes of a regular file, not through a symlink and not blocking on anything else, or None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            return stream.read(MAX_HASH_BYTES + 1)
    except OSError:
        return None


def _resolve(path, root, root_real):
    """(the real path, None), or (None, why not). Component by component from the root rather than os.path.realpath, which stats a link's target wherever it points: a
    link out of the scope or to an excluded file stops here without that target being touched."""
    base = root if _inside(path, root) else root_real
    pending = [part for part in reversed(os.path.relpath(path, base).split(os.sep))]
    current, hops = root_real, 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            current = os.path.dirname(current)
            if not _inside(current, root_real):
                return None, "outside_scope"
            continue
        step = os.path.join(current, part)
        if _excluded(step):
            return None, "privacy"
        try:
            info = os.lstat(step)
        except (FileNotFoundError, NotADirectoryError):
            return os.path.join(step, *reversed(pending)), None
        except OSError:
            return None, "unreadable"
        if not stat.S_ISLNK(info.st_mode):
            current = step
            continue
        hops += 1
        try:
            target = os.readlink(step)
        except OSError:
            return None, "unreadable"
        if hops > 16:
            return None, "unreadable"
        if os.path.isabs(target):
            target = os.path.normpath(target)
            if not _inside(target, root_real):
                return None, "outside_scope"
            if _excluded(target):
                return None, "privacy"
            current, target = root_real, os.path.relpath(target, root_real)
        pending.extend(reversed(target.split(os.sep)))
    return current, None


def _history(cite, real, root_real, budget, stop_at):
    """Whether a commit touched the file since the HEAD its record saw, by the repository the record named. One process, only for a record that states a head."""
    head, toplevel = cite.get("head"), cite.get("toplevel")
    if not (isinstance(head, str) and _HEX.fullmatch(head) and isinstance(toplevel, str)):
        return None
    top = os.path.normpath(toplevel)
    if not _inside(top, root_real) or not _inside(real, top):
        return None
    if budget["git"] <= 0:
        return _not_checked("history_budget")
    budget["git"] -= 1
    command = ["git", "-C", top, "--no-optional-locks", "-c", "core.fsmonitor=", "rev-list", "-1", head + "..HEAD", "--", os.path.relpath(real, top)]
    env = {"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "HOME": "/nonexistent"}
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=max(.01, stop_at - time.monotonic()), env=env)
    except subprocess.TimeoutExpired:
        return _not_checked("deadline")
    except OSError:
        return _not_checked("history_unavailable")
    if done.returncode == 0:
        return _suspect("changed_since_head", cite["path"]) if done.stdout.strip() else None
    if re.search(r"bad revision|unknown revision|Invalid revision", done.stderr):
        return _suspect("recorded_head_unknown", cite["path"])
    return _not_checked("history_unavailable")


def check_one(cite, root, root_real, budget, stop_at):
    """A verdict on one citation, or None when it turns out not to be a file. Nothing outside the root is looked at, and nothing the privacy rules exclude is even stat'ed."""
    path = os.path.normpath(cite["path"])
    if not (_inside(path, root) or _inside(path, root_real)):
        return _not_checked("outside_scope")
    if _excluded(path):
        return _not_checked("privacy")
    real, refused = _resolve(path, root, root_real)
    if refused:
        return _not_checked(refused)
    try:
        info = os.lstat(real)
    except (FileNotFoundError, NotADirectoryError):
        return {"state": "current"} if cite.get("absent") else _suspect("file_gone", cite["path"])
    except OSError:
        return _not_checked("unreadable")
    if cite.get("absent"):
        return _suspect("reappeared", cite["path"])
    if stat.S_ISDIR(info.st_mode):
        return None
    if not stat.S_ISREG(info.st_mode):
        return _not_checked("not_a_file")
    wanted, symbol = cite.get("sha256"), cite.get("symbol")
    held = None
    if (isinstance(wanted, str) and _SHA256.fullmatch(wanted)) or symbol:
        if info.st_size > MAX_HASH_BYTES:
            return _not_checked("too_large")
        held = _read(real)
        if held is None or len(held) > MAX_HASH_BYTES:
            return _not_checked("unreadable")
    if held is not None and wanted:
        if hashlib.sha256(held).hexdigest() != wanted:
            return _suspect("content_changed", cite["path"])
        return {"state": "current"}
    if held is not None and symbol and not re.search(rb"(?<![\w$])" + re.escape(symbol.encode()) + rb"(?![\w$])", held):
        return _suspect("symbol_gone", cite["path"])
    history = _history(cite, real, root_real, budget, stop_at)
    if history is not None and history["state"] == "stale_suspect":
        return history
    if isinstance(cite.get("time"), (int, float)) and info.st_mtime > cite["time"] + TOUCHED_GRACE_SECONDS:
        return _suspect("file_touched_after_record", cite["path"])
    return history or _not_checked("no_hash_baseline")


def _usable_root(root):
    return isinstance(root, str) and os.path.isabs(root) and os.path.normpath(root) != os.sep and os.path.isdir(root)


class Checks:
    """Runs one frame's checks in a thread of their own, so a stat hung on a dead mount costs a frame its bound and nothing else. A hung one holds a slot; when
    none is free the next frame is told busy rather than pile up behind it."""

    def __init__(self, slots=2):
        self._slots = threading.BoundedSemaphore(slots)

    def run(self, cites, root, *, seconds, git_calls):
        """One verdict for each citation, in order: a dict, or None for one that is not a file."""
        if not _usable_root(root):
            return [_not_checked("no_scope_root") for _ in cites]
        if seconds <= 0:
            return [_not_checked("deadline") for _ in cites]
        if not self._slots.acquire(blocking=False):
            return [_not_checked("busy") for _ in cites]
        keys = [json.dumps(cite, sort_keys=True, default=str) for cite in cites]
        found, finished = {}, threading.Event()
        stop_at = time.monotonic() + seconds
        unique = list({key: cite for key, cite in zip(keys, cites)}.items())

        def work():
            try:
                budget = {"git": git_calls}
                for key, cite in unique:
                    if time.monotonic() >= stop_at:
                        break
                    try:
                        found[key] = check_one(cite, os.path.normpath(root), os.path.realpath(root), budget, stop_at)
                    except Exception:
                        found[key] = _not_checked("error")
            finally:
                self._slots.release()
                finished.set()
        threading.Thread(target=work, name="memory-citations", daemon=True).start()
        finished.wait(seconds)
        return [dict(found[key]) if found.get(key) else None if key in found else _not_checked("deadline") for key in keys]


def remaining_budget(seconds, deadline):
    """What a check may take: never more than a quarter of what is left of the frame's own deadline, since a frame past that is withdrawn whole."""
    if deadline is None:
        return seconds
    left = deadline - time.monotonic()
    return min(seconds, left / 4) if left > 0 else 0


def _when(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def cited(record, text, root):
    """What this line cites, most certain first: the files its record states a version of, then the file a tool was asked for, then a path written in the line. A path
    found only by its look counts inside the scope alone, since outside it may not be a path at all."""
    origin = record.get("code_origin") if isinstance(record.get("code_origin"), dict) else {}
    repos = [repo for repo in origin.get("git") or () if isinstance(repo, dict) and isinstance(repo.get("toplevel"), str)]
    when = _when(record.get("event_time"))
    out, seen = [], {}

    def add(path, **baseline):
        if not (isinstance(path, str) and path.startswith("/")):
            return
        if path in seen:
            seen[path].update({k: v for k, v in baseline.items() if k not in seen[path]})
            return
        if len(out) >= PER_LINE:
            return
        cite = {"path": path, **baseline, **({"time": when} if when is not None else {})}
        repo = next((repo for repo in repos if _inside(path, repo["toplevel"].rstrip(os.sep))), None)
        if repo and isinstance(repo.get("head"), str):
            cite.update(head=repo["head"], toplevel=repo["toplevel"])
        seen[path] = cite
        out.append(cite)

    for entry in origin.get("files") or ():
        if isinstance(entry, dict):
            add(entry.get("path"), **({"sha256": entry["sha256"]} if entry.get("sha256") else {}), **({"absent": True} if entry.get("absent") else {}),
                **({"bytes": entry["bytes"]} if type(entry.get("bytes")) is int else {}))
    arguments = record.get("tool_arguments")
    if isinstance(arguments, dict):
        for key in ("filePath", "file_path", "path"):
            add(arguments.get(key))
    root = os.path.normpath(root) if isinstance(root, str) and root else None
    if root and text:
        frames = [(found[1], (found[2] or "").rsplit(".", 1)[-1]) for found in _PY_FRAME.finditer(text)]
        frames += [(found[2], found[1].rsplit(".", 1)[-1]) for found in _JS_FRAME.finditer(text)]
        for path, symbol in frames:
            if _inside(os.path.normpath(path), root):
                add(path, **({"symbol": symbol} if symbol else {}))
        for found in _PATH.finditer(text):
            if _inside(os.path.normpath(found[1]), root):
                add(found[1])
    return out


def verdict_of(verdicts):
    """A line's one verdict from its citations: a suspect one says so, anything not checked keeps it from being called current."""
    verdicts = [verdict for verdict in verdicts if verdict]
    for state in ("stale_suspect", "not_checked", "current"):
        for verdict in verdicts:
            if verdict["state"] == state:
                return verdict
    return None
