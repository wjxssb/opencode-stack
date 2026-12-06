"""Durable state shared by the capabilities: atomic JSON, a content-addressed store, a hash-chained operation
ledger and idempotency records. Everything is a plain file under the capability's state root, so a crash leaves
either the old or the new version of each record, never half of one."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: str | Path, data: bytes, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: str | Path, value, mode: int = 0o600) -> None:
    atomic_write_bytes(path, json.dumps(value, indent=1, ensure_ascii=False, default=str).encode() + b"\n", mode)


def read_json(path: str | Path, default=None):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read())
    except FileNotFoundError:
        return default


@contextmanager
def file_lock(path: str | Path, timeout: float = 30.0):
    """Exclusive advisory lock; raises TimeoutError instead of waiting forever."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"lock busy: {path}")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class CAS:
    """Content-addressed blobs: <root>/<aa>/<sha256>. put() verifies the copy's hash before it is visible."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, digest: str) -> Path:
        return self.root / digest[:2] / digest

    def has(self, digest: str) -> bool:
        return self.path(digest).is_file()

    def put_file(self, src: str | Path) -> str:
        digest = sha256_file(src)
        dst = self.path(digest)
        if dst.is_file() and sha256_file(dst) == digest:
            return digest
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".put.", dir=dst.parent)
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            with open(tmp, "rb") as f:
                os.fsync(f.fileno())
            if sha256_file(tmp) != digest:
                raise IOError(f"CAS copy of {src} changed while copying")
            os.chmod(tmp, 0o400)
            os.replace(tmp, dst)
            fsync_dir(dst.parent)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return digest

    def get_to(self, digest: str, dst: str | Path) -> Path:
        src = self.path(digest)
        if not src.is_file():
            raise FileNotFoundError(f"CAS blob {digest} missing")
        if sha256_file(src) != digest:
            raise IOError(f"CAS blob {digest} is corrupt")
        dst = Path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
        os.close(fd)
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        return dst


class Ledger:
    """Append-only JSONL; each record carries the sha256 of the previous line, so truncation or edits are detectable."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = self.path.with_suffix(".lock")

    def _last_hash(self) -> str:
        if not self.path.exists():
            return "0" * 64
        with open(self.path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65536))
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        return sha256_bytes(lines[-1]) if lines else "0" * 64

    def append(self, record: dict) -> dict:
        with file_lock(self._lock):
            rec = {"ts": round(time.time(), 3), **record, "prev": self._last_hash()}
            line = canonical(rec)
            with open(self.path, "ab") as f:
                f.write(line + b"\n")
                f.flush()
                os.fsync(f.fileno())
            return rec

    def read(self, limit: int | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        lines = [ln for ln in self.path.read_bytes().splitlines() if ln.strip()]
        if limit:
            lines = lines[-limit:]
        return [json.loads(ln) for ln in lines]

    def verify(self) -> dict:
        prev = "0" * 64
        n = 0
        if not self.path.exists():
            return {"ok": True, "records": 0}
        for ln in self.path.read_bytes().splitlines():
            if not ln.strip():
                continue
            rec = json.loads(ln)
            if rec.get("prev") != prev:
                return {"ok": False, "records": n, "broken_at": n}
            prev = sha256_bytes(ln)
            n += 1
        return {"ok": True, "records": n, "head": prev}


class Idempotency:
    """Remembers the result of a write by the host's idempotency key, so a retried call returns the recorded
    outcome instead of applying the change twice.

    begin() answers with a verdict: "run" (first time, or the earlier attempt failed and was rolled back), "replay"
    (done: return rec["result"]), "reused" (the key came with another tool or other arguments: the caller's mistake,
    never the first call's result), "in_progress" (a live process holds it) or "stale" (the process that started it
    is gone without finishing: rec["rev"] says where the document stood, so the caller can tell whether anything was
    committed)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, key: str) -> Path:
        return self.root / (sha256_bytes(key.encode())[:32] + ".json")

    @staticmethod
    def _alive(pid) -> bool:
        try:
            os.kill(int(pid), 0)
            return True
        except (OSError, TypeError, ValueError):
            return False

    def begin(self, key: str | None, tool: str, args_digest: str, *, rev=None):
        """(verdict, record). Without a key every call runs."""
        if not key:
            return "run", None
        p = self._p(key)
        with file_lock(p.with_suffix(".lock"), timeout=5):
            rec = read_json(p)
            if rec and (rec.get("tool"), rec.get("args")) != (tool, args_digest):
                return "reused", rec
            if rec and rec.get("state") == "DONE":
                return "replay", rec
            if rec and rec.get("state") == "RUNNING":
                return ("in_progress" if self._alive(rec.get("pid")) and rec.get("boot") == _boot_id() else "stale"), rec
            atomic_write_json(p, {"key": key, "tool": tool, "args": args_digest, "state": "RUNNING", "rev": rev,
                                  "pid": os.getpid(), "boot": _boot_id(), "ts": time.time()})
        return "run", rec

    def take_over(self, key: str, tool: str, args_digest: str, *, rev=None) -> None:
        """A stale RUNNING record whose effect provably did not happen becomes this process's run."""
        atomic_write_json(self._p(key), {"key": key, "tool": tool, "args": args_digest, "state": "RUNNING", "rev": rev,
                                         "pid": os.getpid(), "boot": _boot_id(), "ts": time.time(), "took_over": True})

    def _end(self, key, state, **fields) -> None:
        if not key:
            return
        p = self._p(key)
        rec = read_json(p) or {}
        atomic_write_json(p, {"key": key, "tool": rec.get("tool"), "args": rec.get("args"), "rev": rec.get("rev"),
                              "state": state, **fields, "ts": time.time()})

    def finish(self, key: str | None, result: dict) -> None:
        self._end(key, "DONE", result=result)

    def fail(self, key: str | None, error: dict) -> None:
        self._end(key, "FAILED", error=error)


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""
