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
    outcome instead of applying the change twice. A key that is still RUNNING after a crash stays UNKNOWN."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, key: str) -> Path:
        return self.root / (sha256_bytes(key.encode())[:32] + ".json")

    def begin(self, key: str | None, tool: str, args_digest: str):
        if not key:
            return None
        p = self._p(key)
        with file_lock(p.with_suffix(".lock"), timeout=5):
            rec = read_json(p)
            if rec:
                return rec
            atomic_write_json(p, {"key": key, "tool": tool, "args": args_digest, "state": "RUNNING",
                                  "pid": os.getpid(), "ts": time.time()})
        return None

    def finish(self, key: str | None, result: dict) -> None:
        if key:
            atomic_write_json(self._p(key), {"key": key, "state": "DONE", "result": result, "ts": time.time()})

    def fail(self, key: str | None, error: dict) -> None:
        if key:
            atomic_write_json(self._p(key), {"key": key, "state": "FAILED", "error": error, "ts": time.time()})
