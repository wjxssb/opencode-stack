#!/usr/bin/env python3
"""Finite protected guardian workspace publication, before executor admission.

Metadata/staging live under the guardian-only volume parent, never one of the
five executor bind roots. A publication is immutable. Recovery does not erase
partial copies or replace already published user edits.
"""
import ctypes
import datetime
import time
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys

spec = importlib.util.spec_from_file_location("protected_workspace", Path(__file__).with_name("workspace.py"))
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
META = ".workspace-publication"
STAGE = ".workspace-stage"
MAX_RECORD = 64 << 20


class PublicationHeld(ValueError):
    pass


def digest(value):
    return "sha256:" + hashlib.sha256(workspace.canonical(value)).hexdigest()


def persistent_identity(root, volume_ref):
    """Bind directory inodes to this pinned filesystem, not a loop slot.

    The volume helper already pins the protected backing image inode/capacity
    and its volume UUID before mount. A loop device number can change on a
    legitimate remount. Kernel f_fsid remains the same for that filesystem.
    All observations in this invocation must still match its current st_dev.
    Existing device-based records deliberately conflict; no inferred migration.
    """
    device = os.fstat(root).st_dev
    filesystem = os.fstatvfs(root).f_fsid
    if not isinstance(filesystem, int) or filesystem == 0:
        raise PublicationHeld("FILESYSTEM_IDENTITY_UNAVAILABLE")
    def observe(info):
        if info.st_dev != device:
            raise PublicationHeld("PUBLICATION_FILESYSTEM_CHANGED")
        return {"volume_ref": volume_ref, "filesystem_id": str(filesystem), "inode": info.st_ino}
    return observe


def read_record(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > MAX_RECORD:
            raise PublicationHeld("UNPROTECTED_PUBLICATION_RECORD")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_RECORD + 1)
        if len(raw) > MAX_RECORD or workspace.stamp(info) != workspace.stamp(os.fstat(fd)):
            raise PublicationHeld("PUBLICATION_RECORD_CHANGED")
        return json.loads(raw)
    finally:
        os.close(fd)


def retain(directory, name, value, checkpoint):
    """Create-only record with file and parent durability; no changed replay."""
    prior = read_record(directory, name)
    if prior is not None:
        if workspace.canonical(prior) != workspace.canonical(value):
            raise PublicationHeld("PUBLICATION_RECORD_CONFLICT")
        return
    raw = workspace.canonical(value) + b"\n"
    if len(raw) > MAX_RECORD:
        raise PublicationHeld("PUBLICATION_RECORD_LIMIT")
    temporary = name + ".pending"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
    except FileExistsError:
        raise PublicationHeld("PARTIAL_PUBLICATION_RECORD") from None
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
        if checkpoint:
            checkpoint("record-synced:" + name)
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(fd)


def directory_at(parent, name):
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)


def verify_content(root, manifest):
    try:
        workspace.verify_content(root, manifest)
    except workspace.WorkspaceRefused as error:
        raise PublicationHeld(str(error)) from error


def materialize(*, source, volume_root, volume_ref, publication_ref, expected_content_ref, max_bytes=1 << 30, max_files=100000, protected_paths=(), exclude=(), checkpoint=None):
    root_path = Path(volume_root)
    if not root_path.is_absolute() or root_path.resolve(strict=True) != root_path:
        raise PublicationHeld("CANONICAL_VOLUME_ROOT_REQUIRED")
    if not all(isinstance(value, str) and 1 <= len(value) <= 512 and "\0" not in value for value in (volume_ref, publication_ref)) or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_content_ref):
        raise PublicationHeld("INVALID_PUBLICATION_IDENTITY")
    request = {"schema_version": 1, "source": str(source), "volume_ref": volume_ref, "publication_ref": publication_ref,
               "expected_content_ref": expected_content_ref, "max_bytes": max_bytes, "max_files": max_files,
               "protected_paths": list(protected_paths), "exclude": list(exclude)}
    request_ref = digest(request)
    root = workspace.open_root(root_path)
    metadata = lock = None
    try:
        identity = persistent_identity(root, volume_ref)
        info = os.fstat(root)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PublicationHeld("GUARDIAN_ONLY_VOLUME_PARENT_REQUIRED")
        try:
            os.mkdir(META, 0o700, dir_fd=root)
            os.fsync(root)
        except FileExistsError:
            pass
        metadata = directory_at(root, META)
        meta_info = os.fstat(metadata)
        if meta_info.st_uid != os.geteuid() or stat.S_IMODE(meta_info.st_mode) != 0o700 or meta_info.st_dev != info.st_dev:
            raise PublicationHeld("UNPROTECTED_PUBLICATION_METADATA")
        lock = os.open("publication.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=metadata)
        lock_info = os.fstat(lock)
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.geteuid() or lock_info.st_nlink != 1 or lock_info.st_mode & 0o077:
            raise PublicationHeld("UNPROTECTED_PUBLICATION_LOCK")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PublicationHeld("PUBLICATION_BUSY") from None
        intent = read_record(metadata, "intent.json")
        if intent is None:
            if set(os.listdir(metadata)) != {"publication.lock"}:
                raise PublicationHeld("ORPHANED_PUBLICATION_METADATA")
            work = directory_at(root, "work")
            try:
                if os.listdir(work) or os.fstat(work).st_dev != info.st_dev:
                    raise PublicationHeld("ORIGINAL_WORK_MUST_BE_EMPTY")
                intent = {"schema_version": 1, "request": request, "request_ref": request_ref,
                          "volume_identity": identity(info), "original_work_identity": identity(os.fstat(work))}
            finally:
                os.close(work)
            retain(metadata, "intent.json", intent, checkpoint)
        if intent["request_ref"] != request_ref or intent["request"] != request or intent["volume_identity"] != identity(info):
            raise PublicationHeld("PUBLICATION_INTENT_CONFLICT")
        if checkpoint:
            checkpoint("intent-durable")
        published = read_record(metadata, "published.json")
        prepared = read_record(metadata, "prepared.json")
        if published is not None:
            if prepared is None or published["request_ref"] != request_ref or published["prepared_ref"] != digest(prepared):
                raise PublicationHeld("PUBLICATION_RECEIPT_CONFLICT")
            work = directory_at(root, "work")
            try:
                if identity(os.fstat(work)) != published["work_identity"]:
                    raise PublicationHeld("PUBLISHED_WORK_IDENTITY_CHANGED")
            finally:
                os.close(work)
            # Deliberately do not re-copy, hash current edits, or normalize modes.
            return {"schema_version": 1, "status": "published", "receipt": published, "receipt_ref": digest(published), "snapshot": prepared["snapshot"]}
        if prepared is None:
            if os.path.lexists(root_path / STAGE):
                raise PublicationHeld("PARTIAL_STAGE_REQUIRES_RECONCILIATION")
            captured = workspace.snapshot(Path(source), root_path / STAGE, max_bytes=max_bytes, max_files=max_files, protected_paths=protected_paths, exclude=exclude)
            if checkpoint:
                checkpoint("copy-complete")
            stage = directory_at(root, STAGE)
            try:
                prepared = {"schema_version": 1, "request_ref": request_ref, "stage_identity": identity(os.fstat(stage)), "snapshot": captured}
            finally:
                os.close(stage)
            retain(metadata, "prepared.json", prepared, checkpoint)
        if prepared["request_ref"] != request_ref or prepared["snapshot"]["digest"] != digest(prepared["snapshot"]["manifest"]) or prepared["snapshot"]["content_ref"] != workspace.content_ref(prepared["snapshot"]["manifest"]) or prepared["snapshot"]["content_ref"] != expected_content_ref:
            raise PublicationHeld("CAPTURED_CONTENT_NOT_ADMITTED")
        if checkpoint:
            checkpoint("prepared-durable")
        work, stage = directory_at(root, "work"), directory_at(root, STAGE)
        try:
            work_id, stage_id = identity(os.fstat(work)), identity(os.fstat(stage))
            if work_id == intent["original_work_identity"] and stage_id == prepared["stage_identity"]:
                if os.listdir(work):
                    raise PublicationHeld("ORIGINAL_WORK_CHANGED")
                verify_content(stage, prepared["snapshot"]["manifest"])
                if checkpoint:
                    checkpoint("before-exchange")
                if identity(os.stat("work", dir_fd=root, follow_symlinks=False)) != intent["original_work_identity"] or os.listdir(work):
                    raise PublicationHeld("ORIGINAL_WORK_CHANGED")
                # Exchange retains the exact old directory; no rmdir or overwrite.
                libc = ctypes.CDLL(None, use_errno=True)
                if libc.renameat2(root, os.fsencode(STAGE), root, b"work", 2) != 0:
                    raise PublicationHeld("WORKSPACE_EXCHANGE_REFUSED")
                os.fsync(root)
                if checkpoint:
                    checkpoint("exchange-durable")
            elif not (work_id == prepared["stage_identity"] and stage_id == intent["original_work_identity"]):
                raise PublicationHeld("PUBLICATION_LAYOUT_AMBIGUOUS")
        finally:
            os.close(work)
            os.close(stage)
        # Read back both names after the atomic boundary. A swapped/changed
        # original or unpublished edit is held, with every byte still retained.
        work, stage = directory_at(root, "work"), directory_at(root, STAGE)
        try:
            if identity(os.fstat(work)) != prepared["stage_identity"] or identity(os.fstat(stage)) != intent["original_work_identity"] or os.listdir(stage):
                raise PublicationHeld("PUBLICATION_LAYOUT_AMBIGUOUS")
            verify_content(work, prepared["snapshot"]["manifest"])
            published = {"schema_version": 1, "request_ref": request_ref, "prepared_ref": digest(prepared),
                         "volume_ref": volume_ref, "publication_ref": publication_ref, "content_ref": expected_content_ref,
                         "source_manifest_ref": prepared["snapshot"]["digest"], "work_identity": identity(os.fstat(work)),
                         "retired_empty_identity": identity(os.fstat(stage))}
            retain(metadata, "published.json", published, checkpoint)
        finally:
            os.close(work)
            os.close(stage)
        if checkpoint:
            checkpoint("published-durable")
        return {"schema_version": 1, "status": "published", "receipt": published, "receipt_ref": digest(published), "snapshot": prepared["snapshot"]}
    finally:
        for fd in (lock, metadata, root):
            if fd is not None:
                os.close(fd)


def verify_published(*, source, volume_root, volume_ref, publication_ref, expected_content_ref, max_bytes=1 << 30, max_files=100000, protected_paths=(), exclude=()):
    """Read-only exact endpoint witness; never overwrite or normalize user work."""
    started_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    started = time.monotonic_ns()
    root_path = Path(volume_root)
    if not root_path.is_absolute() or root_path.resolve(strict=True) != root_path:
        raise PublicationHeld("CANONICAL_VOLUME_ROOT_REQUIRED")
    request = {"schema_version": 1, "source": str(source), "volume_ref": volume_ref, "publication_ref": publication_ref,
               "expected_content_ref": expected_content_ref, "max_bytes": max_bytes, "max_files": max_files,
               "protected_paths": list(protected_paths), "exclude": list(exclude)}
    root = workspace.open_root(root_path)
    metadata = lock = work = None
    try:
        identity = persistent_identity(root, volume_ref)
        info = os.fstat(root)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PublicationHeld("GUARDIAN_ONLY_VOLUME_PARENT_REQUIRED")
        metadata = directory_at(root, META)
        meta = os.fstat(metadata)
        if meta.st_uid != os.geteuid() or stat.S_IMODE(meta.st_mode) != 0o700 or meta.st_dev != info.st_dev:
            raise PublicationHeld("UNPROTECTED_PUBLICATION_METADATA")
        lock = os.open("publication.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=metadata)
        lock_info = os.fstat(lock)
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.geteuid() or lock_info.st_nlink != 1 or lock_info.st_mode & 0o077:
            raise PublicationHeld("UNPROTECTED_PUBLICATION_LOCK")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prepared, published = read_record(metadata, "prepared.json"), read_record(metadata, "published.json")
        if not prepared or not published or prepared["request_ref"] != digest(request) or published["request_ref"] != digest(request) or published["prepared_ref"] != digest(prepared):
            raise PublicationHeld("PUBLISHED_IDENTITY_UNAVAILABLE")
        captured = prepared["snapshot"]
        if captured["digest"] != digest(captured["manifest"]) or workspace.content_ref(captured["manifest"]) != expected_content_ref or captured["content_ref"] != expected_content_ref or published["content_ref"] != expected_content_ref:
            raise PublicationHeld("PUBLISHED_CONTENT_IDENTITY_MISMATCH")
        work = directory_at(root, "work")
        if identity(os.fstat(work)) != published["work_identity"]:
            raise PublicationHeld("PUBLISHED_WORK_IDENTITY_CHANGED")
        verify_content(work, captured["manifest"])
        return {"schema_version": 1, "status": "verified", "receipt": published, "receipt_ref": digest(published), "snapshot": captured,
                "verification": {"kind": "exact-published-workspace-endpoint", "content_ref": expected_content_ref,
                    "started_at": started_at, "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "duration_ms": (time.monotonic_ns() - started) // 1000000}}
    finally:
        for fd in (work, lock, metadata, root):
            if fd is not None: os.close(fd)


def main():
    raw = sys.stdin.buffer.read((1 << 20) + 1)
    if len(raw) > 1 << 20:
        raise PublicationHeld("REQUEST_LIMIT")
    request = json.loads(raw)
    allowed = {"source", "volume_root", "volume_ref", "publication_ref", "expected_content_ref", "max_bytes", "max_files", "protected_paths", "exclude", "action"}
    if not isinstance(request, dict) or request.keys() - allowed:
        raise PublicationHeld("INVALID_REQUEST")
    action = request.pop("action", "materialize")
    if action not in ("materialize", "verify"):
        raise PublicationHeld("INVALID_ACTION")
    print(workspace.canonical((verify_published if action == "verify" else materialize)(**request)).decode())


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"schema_version": 1, "status": "held", "reason": str(error)[:256]}), file=sys.stderr)
        raise SystemExit(77)
