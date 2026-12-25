"""Durable state shared by the capabilities: atomic JSON, a content-addressed store, a hash-chained operation
ledger and idempotency records. Everything is a plain file under the capability's state root, so a crash leaves
either the old or the new version of each record, never half of one."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sys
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


def tree_digest(top: str | Path) -> str:
    """What a package folder holds, as one hash: every folder, file (by its bytes) and link (by what it says) under it, by its path, links never
    followed. Another, a missing or an added file is another digest (2026-12-15, review 40b, finding 10: a version's package is checked by this
    before it is published and before every start)."""
    top = str(top)
    h = hashlib.sha256()
    for here, dirs, files in os.walk(top, followlinks=False):
        dirs.sort()
        rel = os.path.relpath(here, top)
        h.update(b"d\0" + rel.encode(errors="surrogateescape") + b"\n")
        for name in sorted([*files, *(d for d in dirs if os.path.islink(os.path.join(here, d)))]):
            p = os.path.join(here, name)
            r = os.path.normpath(os.path.join(rel, name)).encode(errors="surrogateescape")
            if os.path.islink(p):
                h.update(b"l\0" + r + b"\0" + os.readlink(p).encode(errors="surrogateescape") + b"\n")
            elif os.path.isfile(p):
                h.update(b"f\0" + r + b"\0" + sha256_file(p).encode() + b"\n")
            else:
                h.update(b"o\0" + r + b"\n")
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(here, d))]
    return h.hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_tree(top: str | Path) -> None:
    """Everything under `top` made durable before it is named (review 41b, finding 10): every file's bytes and mode, then every folder's entries
    and mode, the deepest first, `top` last. A link is an entry of its folder (made durable with it); it is not followed. Raises OSError."""
    top = str(top)
    if os.path.islink(top) or not os.path.isdir(top):
        if not os.path.islink(top):
            _fsync_path(top)
        return
    for here, dirs, files in os.walk(top, topdown=False, followlinks=False):
        for name in files:
            p = os.path.join(here, name)
            if not os.path.islink(p):
                _fsync_path(p)
        _fsync_path(here)


def fsync_up(path: str | Path, stop: str | Path) -> None:
    """The folder `path` is in, and every folder above it up to `stop` (made by mkdir -p on the way: their entries are new too)."""
    d, stop = Path(path).parent, Path(stop)
    while True:
        _fsync_path(d)
        if d == stop or d == d.parent or stop not in d.parents:
            return
        d = d.parent


def _fsync_path(p: str | Path) -> None:
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: str | Path, data: bytes, mode: int = 0o600, before_replace=None) -> None:
    """`before_replace(tmp)`: called with the whole new file, just before it takes the path's place (capctl watches who opens it)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if before_replace:
            before_replace(tmp)
        os.replace(tmp, path)
        fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: str | Path, value, mode: int = 0o600, before_replace=None) -> None:
    atomic_write_bytes(path, json.dumps(value, indent=1, ensure_ascii=False, default=str).encode() + b"\n", mode, before_replace)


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


def _record(line: bytes) -> dict | None:
    try:
        r = json.loads(line)
    except ValueError:
        return None
    return r if isinstance(r, dict) else None


class Unsettled(OSError):
    """The ledger as it is seen cannot be shown durable, and nothing durable decides what it is (its folder cannot be synced): nothing is read
    from it as decided, served or changed, until a sync of its folder succeeds (review 42b, finding 9)."""


FAIL_STOP = None  # what a process says as it stops for a durability failure it cannot decide (capctl sets it: its answer on stdout)


def fail_stop(message: str) -> None:
    """The process ends here, at once, as at a crash (os._exit: no caller's cleanup runs, no answer says the change is made or undone). Only for a
    change whose durability failed at its one commit point, where it may or may not survive a power cut: every write before it is crash-safe, so
    what a stop leaves is decided by the next reader, as after any crash, once a sync of its folder succeeds (Ledger._settle). The rule fsync
    failures need (a later fsync may report success for what an earlier one lost), as PostgreSQL's PANIC on a failed fsync."""
    try:
        if FAIL_STOP:
            FAIL_STOP(message)
        sys.stderr.write(f"stopped: {message}\n")
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(75)


class Ledger:
    """Append-only JSONL; each record carries the sha256 of the previous line, so truncation or edits are detectable. A record is in the ledger when
    its line is, ending: what a stop or a full disk left without its end is no record, even when all of the record is there but the newline
    (2026-12-14, sixth review: recovery read such a piece as nothing and the reader as a record). Every reader goes by whole lines (lines), and
    the next writer moves such a piece out of the way (into <name>.torn).

    ONE DURABILITY DECISION FOR EVERY CHANGE (review 42b, finding 9: a ledger put in place whose folder could not be synced was read, served and
    checkpointed as made, though a power cut could take it back). A change is the ledger with one more line, as a whole new file put in its place
    (_commit), in four steps:
      1. <name>.unsettled, DURABLE FIRST (its folder synced): "the line <hash> after the first <size> bytes is VOID". A failure: nothing changed.
      2. the new ledger put in its place (the line is in the file, VOID while the mark is there: every reader leaves it out, lines()).
      3. its folder synced. A failure: the line stays void, durably (the mark is), the ledger before it is put back where it is seen, and the
         append fails: nothing changed, whatever a power cut later keeps of the folder.
      4. the mark removed, and the folder synced: THE COMMIT POINT. Only now is the line made, and the append returns. A failure of that sync
         cannot be decided (the removal may or may not survive a cut): the process stops at once (fail_stop), and nobody is told anything.
    The next writer or reader under the lock (_settle, by mend, writable and every append) first syncs the folder, so that what it reads is what a
    power cut keeps; one it cannot sync refuses (Unsettled), except where a durable mark decides (the line is void: it is taken out of the
    ledger, the mark then removed). So whatever is read as made was durable before it was read, and whatever an append refused is never made."""

    def __init__(self, path: str | Path, make: bool = True):
        self.path = Path(path)
        if make:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = self.path.with_suffix(".lock")
        self.marker = self.path.with_name(self.path.name + ".unsettled")

    def _last_line(self) -> bytes | None:
        """The last whole line, however long: read back from the end until the line before it ends (round 41, the production copy: a
        takeover's entry carries the whole state, 159 KB, and a tail of 64 KiB hashed half of it, so every change after it was refused)."""
        if not self.path.exists():
            return None
        with open(self.path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            back = min(size, 1 << 16)
            while True:
                f.seek(size - back)
                tail = f.read(back)
                end = tail.rfind(b"\n")  # where the last whole line ends (a piece after it is no record)
                while end >= 0:
                    start = tail.rfind(b"\n", 0, end)  # where the line before it ends
                    if start < 0 and back < size:
                        break  # its start is further back: read more
                    line = tail[start + 1:end]
                    if line.strip():
                        return line
                    end = start  # a blank line: the one before it
                if end < 0 and back == size:
                    return None
                back = min(size, back * 4)

    def _last_hash(self) -> str:
        last = self._last_line()
        return sha256_bytes(last) if last is not None else "0" * 64

    def _voided(self) -> dict | None:
        """The mark of a change not made (step 1 of _commit), or None."""
        try:
            m = json.loads(self.marker.read_bytes())
        except FileNotFoundError:
            return None
        except ValueError:
            m = None
        if not isinstance(m, dict) or not isinstance(m.get("void"), str) or not isinstance(m.get("size"), int):
            raise Unsettled(5, "the mark of an unsettled change cannot be read, so it is not known which entry it voids", str(self.marker))
        return m

    def _put(self, data: bytes) -> None:
        """`data` as the ledger: a whole new file, synced, put in its place (its folder is not synced here)."""
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{os.urandom(4).hex()}")
        try:
            with open(tmp, "wb") as f:
                self._write(f, data)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, self.path.stat().st_mode & 0o7777)
            except FileNotFoundError:
                pass
            self._replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _mark(self, mark: dict) -> None:
        """Step 1: the mark, durable (its file and its folder synced) before anything else, or nothing (it is removed again, and this raises)."""
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{os.urandom(4).hex()}")
        try:
            with open(tmp, "wb") as f:
                f.write(canonical(mark) + b"\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.marker)
            fsync_dir(self.path.parent)
        except BaseException:
            tmp.unlink(missing_ok=True)
            self.marker.unlink(missing_ok=True)  # the line it voids was never written: a mark left over voids nothing
            raise

    def _settle(self, sync: bool = True) -> None:
        """Called with the lock held, before anything is written or read as decided. A mark: the line it voids is taken out of the ledger (the
        ledger before it put back), the folder synced, the mark removed; its line was never made, and never will be. Without one: the folder
        synced (`sync`), so that what is read is durable; Unsettled where it cannot be (nothing durable decides what it is)."""
        m = self._voided()
        if m is None:
            if sync:
                try:
                    fsync_dir(self.path.parent)
                except OSError as e:
                    raise Unsettled(e.errno or 5, f"the ledger's folder cannot be synced ({e.strerror or e}), so what it holds now is not known "
                                    "to be what a power cut keeps", str(self.path.parent)) from None
            return
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            data = b""
        lines = [ln for ln in data.split(b"\n")[:-1] if ln.strip()]
        if lines and sha256_bytes(lines[-1]) == m["void"]:
            keep = data[:m["size"]]
            if data[m["size"]:] != lines[-1] + b"\n" or (keep and not keep.endswith(b"\n")):
                raise Unsettled(5, "the ledger is not the ledger before the unsettled change with its line: it is left as it is", str(self.path))
            self._put(keep)
        elif any(sha256_bytes(ln) == m["void"] for ln in lines):
            raise Unsettled(5, "an entry follows the line an unsettled change voids (written by a kernel that does not know the mark): "
                            "it is left as it is", str(self.path))
        fsync_dir(self.path.parent)  # the ledger without the void line, durable: then the mark may go
        self.marker.unlink(missing_ok=True)
        try:
            fsync_dir(self.path.parent)
        except OSError:
            pass  # a mark a power cut brings back voids a line the ledger durably no longer has: nothing

    def _commit(self, old: bytes, line: bytes) -> None:
        """The ledger `old` with `line` after it, made (returns) or not made (raises), decided durably either way (the class says how)."""
        self._mark({"void": sha256_bytes(line), "size": len(old), "pid": os.getpid(), "boot": _boot_id(), "ts": round(time.time(), 3)})
        try:
            self._put(old + line + b"\n")
        except BaseException:
            self.marker.unlink(missing_ok=True)
            raise
        try:
            fsync_dir(self.path.parent)
        except OSError as e:
            try:
                self._settle(sync=False)  # the ledger before it put back where it is seen (the mark keeps the line void whether or not this holds)
            except OSError:
                pass
            raise OSError(e.errno or 5, f"the ledger's folder could not be synced after its new line took its place ({e.strerror or e}); "
                          f"the line is void ({self.marker.name}), nothing was changed") from None
        try:
            os.unlink(self.marker)
        except OSError as e:  # the mark is there, durably: the line is void
            try:
                self._settle(sync=False)
            except OSError:
                pass
            raise OSError(e.errno or 5, f"the mark of the new line could not be removed ({e.strerror or e}); the line is void, nothing was changed") from None
        try:
            fsync_dir(self.path.parent)
        except OSError as e:
            fail_stop(f"{self.path}: the folder could not be synced as its new line was made ({e}); whether it is made is decided by the next "
                      "command once the folder can be synced; nothing is told until then")

    def _mend(self) -> None:
        """The last line whole, or gone. Called with the lock held, so nobody is writing it now."""
        if not self.path.exists():
            return
        with open(self.path, "r+b") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 1))
            if size == 0 or f.read(1) == b"\n":
                return
            back, tail = min(size, 1 << 16), b""
            while True:
                f.seek(size - back)
                tail = f.read(back)
                if b"\n" in tail or back == size:
                    break
                back = min(size, back * 4)
            torn = tail.rsplit(b"\n", 1)[-1]
            with open(self.path.with_name(self.path.name + ".torn"), "ab") as kept:
                kept.write(torn + b"\n")
                kept.flush()
                os.fsync(kept.fileno())
            f.truncate(size - len(torn))
            f.flush()
            os.fsync(f.fileno())

    def mend(self) -> None:
        """What a stopped writer left is settled now, not at the next record: a change it did not make is undone (_settle), and a piece of a
        line without its end is moved out of the way (an older kernel appending meanwhile would join its record to it: 2026-12-14, sixth review,
        finding 2). Raises Unsettled where what the ledger holds cannot be shown durable."""
        with file_lock(self._lock):
            self._clear_temporaries()
            self._settle()
            self._mend()

    def append(self, record: dict) -> dict:
        """The ledger with the record, as a whole new file put in place of the old one: a reader without the lock (a kernel up to 0.1.9 reads
        that way, and parses every line) sees the ledger before or after, never a piece of a line, and a writer of either kernel (they take the
        same lock) appends to a whole one (2026-12-14, seventh review, finding 3). What a stop leaves is a temporary file beside it, cleared here.
        Made when it returns (_commit); an exception: not made."""
        with file_lock(self._lock):
            self._clear_temporaries()
            self._settle()
            self._mend()
            rec = {"ts": round(time.time(), 3), **record, "prev": self._last_hash()}
            with open(self.path, "ab"):  # a ledger that may not be written is not replaced either (a read-only file, as an append finds it)
                pass
            try:
                data = self.path.read_bytes()
            except FileNotFoundError:
                data = b""
            self._commit(data, canonical(rec))
            return rec

    def writable(self) -> None:
        """Raises what an append would meet now (a read-only ledger or folder, one that cannot be synced), without writing anything; a full disk
        shows only when it is written."""
        with file_lock(self._lock):
            self._clear_temporaries()
            self._settle()
            self._mend()
            with open(self.path, "ab"):
                pass
            if not os.access(self.path.parent, os.W_OK):
                raise PermissionError(13, "the ledger's folder cannot be written", str(self.path.parent))

    def append_entry(self, rec: dict) -> None:
        """Appends a record made beforehand, as it is (its "prev" was taken when it was made): refused when the ledger no longer ends where it
        followed then. For the kernel this is the commit of a change (capctl.save): it returns once the entry is made, durably (_commit); an
        exception: the entry is not made, now or after any power cut. A stop before it returns leaves nothing told: the next reader decides."""
        with file_lock(self._lock):
            self._clear_temporaries()
            self._settle()
            self._mend()
            if rec.get("prev") != self._last_hash():
                raise ValueError("the ledger does not end where this record follows it")
            with open(self.path, "ab"):
                pass
            try:
                data = self.path.read_bytes()
            except FileNotFoundError:
                data = b""
            self._commit(data, canonical(rec))

    @staticmethod
    def _write(f, data: bytes) -> None:
        f.write(data)

    @staticmethod
    def _replace(src: Path, dst: Path) -> None:
        os.replace(src, dst)

    def _clear_temporaries(self) -> None:
        """What a stopped append left beside the ledger: never read by anyone, the ledger itself is whole."""
        for p in self.path.parent.glob(f".{self.path.name}.*"):
            pid = p.name[len(self.path.name) + 2:].split(".")[0]
            if pid.isdigit() and pid != str(os.getpid()) and not os.path.exists(f"/proc/{pid}"):
                p.unlink(missing_ok=True)

    def lines(self) -> list[bytes]:
        """The whole lines: what follows the last newline is no record, and a line a mark voids (a change not made: _commit) is none either.
        The mark is looked at before and after the file is read: one removed meanwhile by a settling (the line taken out) still voids it here."""
        before = self._voided()
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return []
        out = [ln for ln in data.split(b"\n")[:-1] if ln.strip()]
        void = {m["void"] for m in (before, self._voided()) if m}
        if void and out:
            if sha256_bytes(out[-1]) in void:
                out.pop()
            elif any(sha256_bytes(ln) in void for ln in out):
                raise Unsettled(5, "an entry follows the line an unsettled change voids: it is not read", str(self.path))
        return out

    def read(self, limit: int | None = None) -> list[dict]:
        lines = self.lines()
        if limit:
            lines = lines[-limit:]
        return [r for r in map(_record, lines) if r is not None]

    def verify(self) -> dict:
        prev = "0" * 64
        n = 0
        for ln in self.lines():
            rec = _record(ln)
            if rec is None or rec.get("prev") != prev:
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
