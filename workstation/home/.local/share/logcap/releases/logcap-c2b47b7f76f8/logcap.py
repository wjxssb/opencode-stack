#!/usr/bin/env python3
"""logcap: hard size caps for log files and log directories that their writers do not bound.

Run from a user timer. Each rule in the rules file is one of:

  {"kind": "file", "path": P, "max_bytes": N, "keep": K, "mode": "rename" | "copytruncate"}
      When P is larger than N, shift P.1..P.(K-1) up by one, move P to P.1 and drop P.(K+1) and older.
      rename:       for writers that reopen the file for every write (open/append/close).
      copytruncate: for writers that hold the file open with O_APPEND; the copy keeps the mode,
                    then the live file is truncated in place so the writer keeps its descriptor.
      "keep_header_lines": H (copytruncate only) keeps the first H lines (CSV headers): the truncate cuts after them.
      K = 0 means no rotated copy is kept: the live file is truncated (copytruncate) or removed (rename).
      Worst case on disk: (K + 1) * N plus whatever is written between two timer runs.

  {"kind": "dir", "path": D, "glob": G, "max_bytes": N, "target_bytes": T, "min_keep": M,
   "protect": [glob, ...]}
      When the entries of D matching G (files or directories) add up to more than N bytes, delete the
      oldest entries (by mtime) until the total is at most T, but always keep the M newest and never
      touch entries matching a protect glob (for example the active log file).

Paths may start with ~. Symlinks are resolved so the target is rotated and the link stays.
Every action is printed as one JSON line; --dry-run prints what would happen and changes nothing.
"""
import argparse
import fcntl
import fnmatch
import json
import os
import shutil
import sys
import time
from pathlib import Path

VERSION = "1.0.0"


def emit(**fields):
    fields.setdefault("at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def size_of(p: Path) -> int:
    try:
        if p.is_symlink():
            return 0
        if p.is_dir():
            total = 0
            for root, _dirs, files in os.walk(p):
                for f in files:
                    try:
                        total += os.lstat(os.path.join(root, f)).st_size
                    except OSError:
                        pass
            return total
        return p.stat().st_size
    except OSError:
        return 0


def resolve(path: str) -> Path:
    return Path(os.path.realpath(os.path.expanduser(path)))


def rotate_file(rule, dry):
    p = resolve(rule["path"])
    max_bytes = int(rule["max_bytes"])
    keep = int(rule.get("keep", 1))
    mode = rule.get("mode", "rename")
    if mode not in ("rename", "copytruncate"):
        raise ValueError(f"unknown mode {mode!r}")
    if not p.is_file():
        emit(rule=rule["name"], action="skip", reason="missing", path=str(p))
        return
    size = p.stat().st_size
    if size <= max_bytes:
        emit(rule=rule["name"], action="ok", path=str(p), bytes=size, cap=max_bytes)
        return
    plan = []
    # Drop rotated copies beyond keep (also any stale higher-numbered ones).
    for q in sorted(p.parent.glob(p.name + ".*")):
        suffix = q.name[len(p.name) + 1:]
        if suffix.isdigit() and int(suffix) >= keep and keep >= 0:
            plan.append(("remove", q, None))
    for i in range(keep - 1, 0, -1):
        src = p.with_name(f"{p.name}.{i}")
        if src.exists():
            plan.append(("rename", src, p.with_name(f"{p.name}.{i + 1}")))
    if mode == "rename":
        if keep > 0:
            plan.append(("rename", p, p.with_name(p.name + ".1")))
        else:
            plan.append(("remove", p, None))
    else:
        if keep > 0:
            plan.append(("copy", p, p.with_name(p.name + ".1")))
        plan.append(("truncate", p, None))
    emit(rule=rule["name"], action="rotate" if not dry else "would-rotate", path=str(p), bytes=size,
         cap=max_bytes, mode=mode, keep=keep, steps=[[a, str(s), str(d) if d else None] for a, s, d in plan])
    if dry:
        return
    st = p.stat()
    for action, src, dst in plan:
        if action == "remove":
            # Only a .N file > keep is removed here; the live file only under rename/keep=0.
            src.unlink(missing_ok=True)
        elif action == "rename":
            os.replace(src, dst)
        elif action == "copy":
            tmp = dst.with_name(dst.name + ".logcap-tmp")
            with open(src, "rb") as fi, open(tmp, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1024 * 1024)
            os.chmod(tmp, st.st_mode & 0o7777)
            os.replace(tmp, dst)
        elif action == "truncate":
            # With keep_header_lines the file is cut right after its own first lines, in one truncate,
            # so an O_APPEND writer can never land a row in front of the header.
            header = b""
            n = int(rule.get("keep_header_lines", 0))
            if n:
                with open(src, "rb") as f:
                    header = b"".join(f.readline() for _ in range(n))
            with open(src, "r+b") as f:
                f.truncate(len(header))
            os.chmod(src, st.st_mode & 0o7777)


def prune_dir(rule, dry):
    d = resolve(rule["path"])
    if not d.is_dir():
        emit(rule=rule["name"], action="skip", reason="missing", path=str(d))
        return
    pattern = rule.get("glob", "*")
    protect = rule.get("protect", [])
    max_bytes = int(rule["max_bytes"])
    target = int(rule.get("target_bytes", max_bytes))
    min_keep = int(rule.get("min_keep", 1))
    entries = []
    for q in d.iterdir():
        if not fnmatch.fnmatch(q.name, pattern) or q.is_symlink():
            continue
        if any(fnmatch.fnmatch(q.name, g) for g in protect):
            continue
        try:
            mtime = q.lstat().st_mtime
        except OSError:
            continue
        entries.append((mtime, q, size_of(q)))
    total = sum(s for _m, _q, s in entries)
    if total <= max_bytes:
        emit(rule=rule["name"], action="ok", path=str(d), bytes=total, cap=max_bytes, entries=len(entries))
        return
    entries.sort()  # oldest first
    removable = entries[:max(0, len(entries) - min_keep)]
    victims = []
    for _m, q, s in removable:
        if total <= target:
            break
        victims.append((q, s))
        total -= s
    emit(rule=rule["name"], action="prune" if not dry else "would-prune", path=str(d), cap=max_bytes,
         target=target, remove=[q.name for q, _s in victims], freed=sum(s for _q, s in victims), left=total)
    if dry:
        return
    for q, _s in victims:
        if q.is_dir():
            shutil.rmtree(q, ignore_errors=True)
        else:
            q.unlink(missing_ok=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Apply hard size caps to log files and log directories.")
    ap.add_argument("--rules", required=True, help="rules JSON file")
    ap.add_argument("--dry-run", action="store_true", help="print what would change; change nothing")
    ap.add_argument("--only", action="append", default=[], help="run only the named rule (repeatable)")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args(argv)
    rules = json.loads(Path(args.rules).read_text())
    lock_path = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "logcap.lock"
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit(action="skip", reason="another logcap run holds the lock")
            return 0
        failures = 0
        for rule in rules["rules"]:
            if args.only and rule["name"] not in args.only:
                continue
            try:
                if rule["kind"] == "file":
                    rotate_file(rule, args.dry_run)
                elif rule["kind"] == "dir":
                    prune_dir(rule, args.dry_run)
                else:
                    raise ValueError(f"unknown kind {rule['kind']!r}")
            except Exception as e:  # one bad rule must not stop the others
                failures += 1
                emit(rule=rule.get("name"), action="error", error=f"{type(e).__name__}: {e}")
        return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
