"""Zoekt plane: index maintenance + exact/regex/code search (CLI -jsonl).

Layout: ONE shared shard directory holds shards for every repository:
  state/zoekt/all/*.zoekt
  state/zoekt-roots/<safe_repo_id> -> repo working tree (stable symlink name)

zoekt-index names a repository after the indexed directory basename and, on
each run, replaces only that repository's shards inside the shared index dir.
Re-indexing repo A therefore never disturbs repo B's shards, and a single
`zoekt` query sees every repository at once. Per-repo filtering uses zoekt's
`r:` (repository) clause.

Freshness strategy: full rebuild per repo, triggered on initial add, explicit
refresh, and debounced bursts from the file watcher.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import APPLIANCE_ROOT, STATE_DIR

ZOEKT = f"{APPLIANCE_ROOT}/tools/bin/zoekt"
ZOEKT_BOUNDED = f"{APPLIANCE_ROOT}/tools/bin/zoekt-bounded"
ZOEKT_INDEX = f"{APPLIANCE_ROOT}/tools/bin/zoekt-index"
SHARD_DIR = f"{STATE_DIR}/zoekt/all"
ROOTS_DIR = f"{STATE_DIR}/zoekt-roots"
MAX_SEARCH_FILES = 100
MAX_SEARCH_BYTES = 4_194_304
_search_slots = threading.BoundedSemaphore(1)

IGNORE_DIRS = (".git,node_modules,vendor,dist,build,out,target,coverage,"
               "__pycache__,.venv,venv,.next,bazel-out,assets,snapshots,"
               "fixtures,model-weights,.idea,.vscode")

QUERY_MODE_MAP = {
    "literal": "",
    "regex": "regex:",
    "symbol": "sym:",
    "path": "file:",
}


def safe_id(repo_id: str) -> str:
    return repo_id.strip("/").replace("/", "_")


def shard_dir() -> Path:
    d = Path(SHARD_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def repo_indexed_lexically(repo_id: str) -> bool:
    """Cheap proxy: any shard exists and mentions this repo."""
    d = Path(SHARD_DIR)
    if not any(d.glob("*.zoekt")):
        return False
    sid = safe_id(repo_id)
    # zoekt supports searching by repo clause; presence check via quick query.
    res = search(" ", repo=repo_id, limit=1, timeout=20)
    return not res.get("error")


def repo_display_name(repo_id: str, path: str) -> str:
    """Zoekt repository name: directory basename, uniquified across repos.

    zoekt-index derives the repository name from the indexed directory's
    basename and refuses to follow symlinked roots, so uniqueness comes from a
    registry-side check rather than synthetic path names.
    """
    stored = _stored_repo_name(repo_id)
    if stored:
        return stored
    base = Path(path).resolve().name
    taken = _taken_names(exclude=repo_id)
    if base not in taken:
        return base
    i = 2
    while f"{base}__{i}" in taken:
        i += 1
    return f"{base}__{i}"


def _stored_repo_name(repo_id: str) -> Optional[str]:
    from .registry import get_repo
    rec = get_repo(repo_id)
    return rec.get("zoekt_name") if rec else None


def _process_environment(memory_limit: str) -> Dict[str, str]:
    env = os.environ.copy()
    env.update(GOMAXPROCS="1", GOMEMLIMIT=memory_limit)
    # Debian installs Universal Ctags as "ctags"; the pinned Zoekt release
    # auto-detects only "universal-ctags", silently dropping symbol metadata.
    if not env.get("CTAGS_COMMAND") and not shutil.which("universal-ctags"):
        ctags = shutil.which("ctags")
        if ctags:
            env["CTAGS_COMMAND"] = ctags
    return env


def _run_to_files(cmd: List[str], stdout: Any, stderr: Any, timeout: float,
                  memory_limit: str) -> int:
    # Files avoid accumulating CLI stdout/stderr in Python RAM. A fresh process
    # group lets deadline cleanup include ctags children launched by the indexer.
    proc = subprocess.Popen(cmd, stdout=stdout, stderr=stderr,
                            env=_process_environment(memory_limit), start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise


def _tail(stream: Any, size: int) -> str:
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell() - size))
    return stream.read(size).decode("utf-8", "replace")


def _taken_names(exclude: Optional[str] = None) -> "set[str]":
    # cheap filesystem-free uniqueness via registry
    try:
        from .registry import list_repos
        names = set()
        for r in list_repos():
            if exclude and r.get("repo_id") == exclude:
                continue
            n = r.get("zoekt_name")
            if n:
                names.add(n)
        return names
    except Exception:
        return set()


def index_repo(repo_id: str, path: str, repo_name: Optional[str] = None,
               timeout: int = 3600) -> Dict[str, Any]:
    """(Re)index one repository into the shared shard dir."""
    name = repo_name or repo_display_name(repo_id, path)
    cmd = [
        ZOEKT_INDEX,
        "-index", str(shard_dir()),
        "-ignore_dirs", IGNORE_DIRS,
        "-parallelism", "1",
        str(Path(path).resolve()),
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="cgci-zoekt-meta-") as tmp, tempfile.TemporaryFile() as stderr:
            # A uniquified name must reach Zoekt itself. Previously it existed
            # only in our registry while the index used the root's basename.
            meta = Path(tmp) / "repo.json"
            meta.write_text(json.dumps({"Name": name}), encoding="utf-8")
            cmd[1:1] = ["-meta", str(meta)]
            rc = _run_to_files(cmd, subprocess.DEVNULL, stderr, timeout, "384MiB")
            return {"ok": rc == 0, "stderr": _tail(stderr, 1500),
                    "shard_dir": SHARD_DIR, "repo_name": name}
    except subprocess.TimeoutExpired:
        return {"ok": False, "stderr": "zoekt-index timeout", "shard_dir": SHARD_DIR}
    except FileNotFoundError as e:
        return {"ok": False, "stderr": f"zoekt-index missing: {e}", "shard_dir": SHARD_DIR}


def _decode_line(raw: Any) -> str:
    if isinstance(raw, list):
        try:
            return bytes(raw).decode("utf-8", "replace")
        except Exception:
            return ""
    if isinstance(raw, str):
        try:
            return base64.b64decode(raw).decode("utf-8", "replace")
        except Exception:
            return raw
    return ""


def search(query: str, mode: str = "literal", repo: Optional[str] = None,
           limit: int = 30, timeout: int = 30) -> Dict[str, Any]:
    """Query the zoekt plane. `repo` = repo_id (path-based) or None for all."""
    if not query:
        return {"matches": [], "truncated": False, "stats": ""}
    if mode not in QUERY_MODE_MAP or limit < 1 or timeout <= 0:
        return {"matches": [], "truncated": False, "stats": "", "error": "INVALID_ARGUMENTS"}
    if not Path(SHARD_DIR).exists() or not any(Path(SHARD_DIR).glob("*.zoekt")):
        return {"matches": [], "truncated": False, "stats": "", "error": "SEARCH_UNAVAILABLE"}

    limit_capped = limit > MAX_SEARCH_FILES
    limit = min(limit, MAX_SEARCH_FILES)
    cmd = [ZOEKT_BOUNDED, "-index_dir", SHARD_DIR, "-mode", mode,
           "-limit", str(limit), "-timeout", f"{max(1, int(timeout * 1_000_000_000))}ns"]
    if repo:
        # Query the name recorded at successful indexing, never recompute a
        # suffix based on other repos added since that index was built.
        name = _stored_repo_name(repo) or Path(repo).resolve().name
        cmd += ["-repo", name]
    cmd += ["--", query]
    if not _search_slots.acquire(blocking=False):
        return {"matches": [], "truncated": False, "stats": "", "error": "SEARCH_BUSY", "retryable": True}
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            rc = _run_to_files(cmd, stdout, stderr, timeout + 5, "256MiB")
            stdout.seek(0)
            raw = stdout.read(MAX_SEARCH_BYTES + 1)
            if len(raw) > MAX_SEARCH_BYTES:
                return {"matches": [], "truncated": True, "stats": "", "error": "SEARCH_RESPONSE_TOO_LARGE"}
            try:
                data = json.loads(raw)
            except ValueError:
                return {"matches": [], "truncated": True, "stats": _tail(stderr, 300), "error": "SEARCH_INVALID_RESPONSE"}
            if not isinstance(data, dict) or not isinstance(data.get("files", []), list):
                return {"matches": [], "truncated": True, "stats": "", "error": "SEARCH_INVALID_RESPONSE"}
            if rc != 0 or data.get("error"):
                # A native timeout can return useful partial files. Keep them
                # below while retaining the explicit error and truncation flag.
                if not data.get("files"):
                    return {"matches": [], "truncated": True, "stats": _tail(stderr, 300),
                            "error": data.get("error") or "SEARCH_FAILED", "detail": data.get("detail", "")[:300]}
    except subprocess.TimeoutExpired:
        return {"matches": [], "truncated": True, "stats": "timeout", "error": "SEARCH_TIMEOUT"}
    except OSError as e:
        return {"matches": [], "truncated": False, "stats": "", "error": "SEARCH_UNAVAILABLE", "detail": str(e)}
    finally:
        _search_slots.release()

    matches: List[Dict[str, Any]] = []
    for d in data.get("files", [])[:limit]:
        lms = []
        for lm in d.get("LineMatches", [])[:12]:
            lms.append({
                # Zoekt LineNumber is already one-based.
                "line": int(lm.get("LineNumber", 0)),
                "text": _decode_line(lm.get("Line")).rstrip("\r\n")[:500],
                "score": lm.get("Score"),
            })
        matches.append({
            "repo": d.get("Repository") or "",
            "file": d.get("FileName") or "",
            "language": d.get("Language"),
            "score": d.get("Score"),
            "line_matches": lms,
        })
        if len(matches) >= limit:
            break

    result = {
        "matches": matches,
        "truncated": bool(data.get("truncated")) or limit_capped,
        "stats": json.dumps(data.get("stats", {}), separators=(",", ":"))[:1000],
    }
    if data.get("error"):
        result["error"] = data["error"]
    if limit_capped:
        result["limit_capped"] = MAX_SEARCH_FILES
    return result
