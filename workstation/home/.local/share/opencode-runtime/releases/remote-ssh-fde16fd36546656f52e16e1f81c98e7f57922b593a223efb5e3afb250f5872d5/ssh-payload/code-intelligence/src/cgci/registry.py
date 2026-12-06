"""Repo registry: canonical record for every indexed repository.

Each record carries the identity + freshness contract required by the MCP
layer: repo_id, path, branch, commit_sha, working_tree_dirty,
index_generation, last_updated, scip_languages, fallback languages.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import REGISTRY_PATH

_LOCK = threading.Lock()


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(reg: Dict[str, Dict[str, Any]]) -> None:
    tmp = REGISTRY_PATH + ".tmp"
    os.makedirs(os.path.dirname(REGISTRY_PATH), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, REGISTRY_PATH)


def repo_id_for(path: str) -> str:
    """Stable repo id: absolute path with separators replaced."""
    return Path(path).resolve().as_posix()


def list_repos() -> List[Dict[str, Any]]:
    with _LOCK:
        return sorted(_load().values(), key=lambda r: r.get("repo_id", ""))


def get_repo(repo_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        return _load().get(repo_id)


def resolve_repo(repo: Optional[str]) -> Optional[Dict[str, Any]]:
    """Resolve a repo by id, path fragment or name. None = not registered."""
    if not repo:
        return None
    with _LOCK:
        reg = _load()
    if repo in reg:
        return reg[repo]
    for rid, r in reg.items():
        if r.get("name") == repo or rid.endswith(repo.rstrip("/")) or rid == repo:
            return r
    # basename match as last resort
    base = repo.rstrip("/").rsplit("/", 1)[-1]
    for rid, r in reg.items():
        if rid.rstrip("/").rsplit("/", 1)[-1] == base:
            return r
    return None


def default_repo() -> Optional[Dict[str, Any]]:
    """Most recently updated repo (used when caller gives no repo hint)."""
    rs = list_repos()
    if not rs:
        return None
    return max(rs, key=lambda r: r.get("last_updated", 0))


def upsert_repo(record: Dict[str, Any]) -> Dict[str, Any]:
    rid = record["repo_id"]
    with _LOCK:
        reg = _load()
        prev = reg.get(rid, {})
        prev.update(record)
        reg[rid] = prev
        _save(reg)
        return prev


def remove_repo(repo_id: str) -> bool:
    with _LOCK:
        reg = _load()
        if repo_id in reg:
            del reg[repo_id]
            _save(reg)
            return True
        return False


def next_generation(repo_id: str) -> int:
    with _LOCK:
        reg = _load()
        gen = int(reg.get(repo_id, {}).get("index_generation", 0)) + 1
        return gen


def git_head(path: str) -> Dict[str, Any]:
    """Return branch / commit_sha / working_tree_dirty for a git working tree."""
    out: Dict[str, Any] = {"branch": None, "commit_sha": None, "working_tree_dirty": False}
    p = Path(path)
    if not (p / ".git").exists() and not (p).is_dir():
        return out
    import subprocess

    def run(*args: str) -> Optional[str]:
        try:
            r = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(p), *args],
                capture_output=True, text=True, timeout=20,
            )
            return r.stdout.strip() if r.returncode == 0 else None
        except Exception:
            return None

    sha = run("rev-parse", "HEAD")
    out["commit_sha"] = sha
    out["branch"] = run("rev-parse", "--abbrev-ref", "HEAD")
    if sha:
        dirty = run("status", "--porcelain")
        out["working_tree_dirty"] = bool(dirty)
    return out


def freshness(record: Dict[str, Any]) -> str:
    """Human-usable freshness label for MCP responses."""
    if not record.get("index_generation"):
        return "never_indexed"
    age = time.time() - float(record.get("last_updated", 0))
    head = git_head(record["path"])
    dirty = head.get("working_tree_dirty")
    stale_head = (
        head.get("commit_sha")
        and record.get("commit_sha")
        and head["commit_sha"] != record["commit_sha"]
    )
    parts = []
    parts.append("working_tree_dirty=true" if dirty else "working_tree_dirty=false")
    if stale_head:
        parts.append("head_moved_since_index")
    n_inc = int(record.get("incremental_saves_since_full_index") or 0)
    if n_inc:
        parts.append(f"incremental_tree_sitter_saves={n_inc}")
    n_tomb = int(record.get("active_tombstones") or 0)
    if n_tomb:
        parts.append(f"tombstones={n_tomb}")
    if age < 120:
        parts.append("fresh")
    elif age < 3600:
        parts.append("recent")
    else:
        parts.append(f"age_{int(age // 60)}min")
    if head.get("commit_sha") and not record.get("commit_sha"):
        parts.append("commit_unknown_at_index")
    return ";".join(parts)
