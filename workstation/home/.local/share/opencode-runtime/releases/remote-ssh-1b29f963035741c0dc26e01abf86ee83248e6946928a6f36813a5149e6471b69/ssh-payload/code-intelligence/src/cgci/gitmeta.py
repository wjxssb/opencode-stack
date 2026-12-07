"""Git structural history: churn, authors, co-change pairs, hotspots.

Keeps only maintenance-useful aggregates (task §23) — not a full history graph.
Stored per repo as JSON under state/gitstats/<safe_id>.json; refreshed on
demand (analyze_impact / explain_architecture) with a TTL.
"""

from __future__ import annotations

import json
import os
import subprocess
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import GITS_TATS_DIR, APPLIANCE_ROOT

_REFRESH_GUARD = threading.Lock()
_REFRESH_SLOTS: Dict[str, Dict[str, Any]] = {}
MAX_REFRESH_REPOS = 128
MAX_CACHE_BYTES = 2_097_152


def _refresh_slot(repo_id: str) -> Optional[Dict[str, Any]]:
    with _REFRESH_GUARD:
        if repo_id not in _REFRESH_SLOTS:
            if len(_REFRESH_SLOTS) >= MAX_REFRESH_REPOS:
                idle = [key for key, slot in _REFRESH_SLOTS.items() if not slot['users']]
                if not idle:
                    return None
                del _REFRESH_SLOTS[min(idle, key=lambda key: _REFRESH_SLOTS[key]['used_at'])]
            _REFRESH_SLOTS[repo_id] = {'lock': threading.Lock(), 'users': 0, 'used_at': time.monotonic()}
        slot = _REFRESH_SLOTS[repo_id]
        slot['users'] += 1
        slot['used_at'] = time.monotonic()
        return slot


def _cached(repo_id: str, ttl: int) -> Optional[Dict[str, Any]]:
    sp = _stats_path(repo_id)
    try:
        stat = sp.stat()
        if time.time() - stat.st_mtime < ttl and stat.st_size <= MAX_CACHE_BYTES:
            with sp.open(encoding='utf-8') as stream:
                data = json.load(stream)
            if isinstance(data, dict) and data.get('repo_id') == repo_id:
                return data
    except (OSError, ValueError):
        pass
    return None


def _write_cache(repo_id: str, data: Dict[str, Any]) -> None:
    sp = _stats_path(repo_id)
    sp.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=sp.parent,
                                         prefix=sp.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream)
        os.replace(temporary, sp)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _safe(repo_id: str) -> str:
    return repo_id.strip("/").replace("/", "_")


def _stats_path(repo_id: str) -> Path:
    return Path(GITS_TATS_DIR) / f"{_safe(repo_id)}.json"


def _git(repo: str, *args: str, timeout: int = 120) -> Optional[str]:
    try:
        r = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def refresh(repo_id: str, path: str, max_commits: int = 3000, ttl: int = 3600) -> Dict[str, Any]:
    """Recompute churn/co-change/hotspot stats. Cached with TTL."""
    cache = _cached(repo_id, ttl)
    if cache is not None:
        return cache
    slot = _refresh_slot(repo_id)
    if slot is None:
        return {'repo_id': repo_id, 'available': False, 'error': 'GIT_HISTORY_BUSY', 'retryable': True}
    acquired = False
    try:
        acquired = slot['lock'].acquire(timeout=.25)
        if not acquired:
            return {'repo_id': repo_id, 'available': False, 'error': 'GIT_HISTORY_BUSY', 'retryable': True}
        # A previous reader may have refreshed the same cache while we waited.
        cache = _cached(repo_id, ttl)
        if cache is not None:
            return cache
        return _refresh_locked(repo_id, path, max_commits)
    finally:
        if acquired:
            slot['lock'].release()
        with _REFRESH_GUARD:
            slot['users'] -= 1


def _refresh_locked(repo_id: str, path: str, max_commits: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"repo_id": repo_id, "available": False}
    # numstat over recent history: A = added, D = deleted per file per commit
    # Git output and co-change counts can dwarf the final 400 rows. Keep
    # both on disk instead of retaining O(files²) Python objects in the daemon.
    try:
        with ExitStack() as stack:
            log = stack.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace"))
            result = subprocess.run(["git", "--no-optional-locks", "-C", path, "log",
                f"-{max_commits}", "--name-only", "--format=%x00%H|%ct|%an"],
                stdout=log, stderr=subprocess.DEVNULL, text=True, timeout=120)
            if result.returncode:
                out["error"] = "git log failed or not a git repo"
                return out
            log.seek(0)
            pair_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="cgci-cochange-"))
            cochange = stack.enter_context(closing(sqlite3.connect(str(Path(pair_dir) / "pairs.sqlite"))))
            cochange.execute("PRAGMA cache_size=-1024")
            cochange.execute("CREATE TABLE pairs (a TEXT, b TEXT, n INTEGER, PRIMARY KEY(a,b)) WITHOUT ROWID")
            oversized_commits = commits = 0
            churn: Counter = Counter()
            last_changed: Dict[str, int] = {}
            record: List[str] = []
            meta: Optional[List[str]] = None

            def flush(m: List[str], rec: List[str]) -> None:
                nonlocal commits, oversized_commits
                if not m:
                    return
                commits += 1
                sha, ct, author = m
                files = [f for f in dict.fromkeys(rec) if f]
                for f in files:
                    churn[f] += 1
                    try:
                        last_changed[f] = max(last_changed.get(f, 0), int(ct))
                    except ValueError:
                        pass
                # Keep ordinary commits exact, while disclosing omission of
                # quadratic co-change evidence for bulk changes.
                if len(files) > 200:
                    oversized_commits += 1
                    return
                cochange.executemany("INSERT INTO pairs VALUES (?, ?, 1) ON CONFLICT(a,b) DO UPDATE SET n=n+1",
                    (tuple(sorted((files[i], files[j])))
                     for i in range(len(files)) for j in range(i + 1, len(files))))

            for line in log:
                if line.startswith("\x00"):
                    if meta:
                        flush(meta, record)
                    meta = line.strip().lstrip("\x00").split("|", 2)
                    record = []
                elif line.strip():
                    record.append(line.strip())
            if meta:
                flush(meta, record)
            hotspots = [{"file": f, "churn": c, "last_changed": last_changed.get(f)}
                        for f, c in churn.most_common(200)]
            top_cochange = [{"a": a, "b": b, "count": n} for a, b, n in
                cochange.execute("SELECT a,b,n FROM pairs WHERE n>=3 ORDER BY n DESC,a,b LIMIT 400")]
    except (OSError, subprocess.TimeoutExpired, sqlite3.Error, ValueError) as exc:
        out.update(error="GIT_HISTORY_UNAVAILABLE", detail=str(exc)[:300])
        return out
    out.update({
        "available": True,
        "commits_analyzed": commits,
        "files_touched": len(churn),
        "hotspots": hotspots,
        "cochange": top_cochange,
        "cochange_truncated": bool(oversized_commits),
        "cochange_oversized_commits": oversized_commits,
        "generated_at": time.time(),
    })
    try:
        _write_cache(repo_id, out)
    except OSError:
        pass
    return out


def load(repo_id: str, path: str, max_age: int = 3600) -> Dict[str, Any]:
    return refresh(repo_id, path, ttl=max_age)


def cochange_partners(stats: Dict[str, Any], file_path: str, rel_file: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Files that historically change together with the given file."""
    if not stats.get("available"):
        return []
    rels = []
    wanted = {file_path, rel_file}
    for row in stats.get("cochange", []):
        if row["a"] in wanted and row["b"] in wanted:
            continue
        if row["a"] in wanted:
            rels.append({"file": row["b"], "count": row["count"]})
        elif row["b"] in wanted:
            rels.append({"file": row["a"], "count": row["count"]})
        if len(rels) >= limit:
            break
    rels.sort(key=lambda x: -x["count"])
    return rels


def hotspot_score(stats: Dict[str, Any], rel_file: str) -> Optional[int]:
    for row in stats.get("hotspots", [])[:200]:
        if row["file"] == rel_file:
            return row["churn"]
    return None
