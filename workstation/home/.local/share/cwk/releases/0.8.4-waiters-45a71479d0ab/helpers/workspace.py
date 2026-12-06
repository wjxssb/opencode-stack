#!/usr/bin/env python3
"""Protected cwkd workspace copier. This is a finite helper, never a daemon.

Only the trusted launcher invokes this helper with operator-admitted roots. It
copies bytes into a fresh private directory and never grants roots from worker
JSON. The single exception that writes a host workspace is `apply`: cwkd calls
it only after canonical acceptance, to publish exact accepted output bytes over
an exact input preimage (see apply_output).
"""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import posixpath
import re
import stat
import sys


class WorkspaceRefused(ValueError):
    pass


class OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


def beneath(directory, name, flags):
    """Resolve a single observed child against its already opened directory."""
    if platform.machine() != "x86_64":
        raise WorkspaceRefused("UNSUPPORTED_OPENAT2_PLATFORM")
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise WorkspaceRefused("INVALID_CHILD_NAME")
    name.encode("utf-8", errors="strict")
    # RESOLVE_BENEATH | NO_MAGICLINKS | NO_SYMLINKS | NO_XDEV.
    how = OpenHow(flags | os.O_CLOEXEC, 0, 0x08 | 0x02 | 0x04 | 0x01)
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(437, directory, ctypes.c_char_p(os.fsencode(name)), ctypes.byref(how), ctypes.sizeof(how))
    if result < 0:
        code = ctypes.get_errno()
        raise WorkspaceRefused(f"BENEATH_OPEN_REFUSED:{errno.errorcode.get(code, code)}")
    return result


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def open_root(path):
    """Pin an admitted absolute root without following any parent symlink."""
    if platform.machine() != "x86_64":
        raise WorkspaceRefused("UNSUPPORTED_OPENAT2_PLATFORM")
    how = OpenHow(os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, 0, 0x02 | 0x04)
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(437, -100, ctypes.c_char_p(os.fsencode(path)), ctypes.byref(how), ctypes.sizeof(how))
    if result < 0:
        code = ctypes.get_errno()
        raise WorkspaceRefused(f"ROOT_OPEN_REFUSED:{errno.errorcode.get(code, code)}")
    return result


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(source, destination, *, max_bytes=1 << 30, max_files=100000, protected_paths=(), exclude=(), checkpoint=None, source_fd=None):
    """Copy through pinned FDs, fail on races/links/special files, never follow links.

    The destination must be in a protected launcher-owned parent. A failed copy
    remains quarantined (no completion manifest); callers must not publish it.
    `checkpoint` is only an in-process fault-test seam, never a wire parameter.
    `source_fd` is only supplied by the exact-owner volume helper; the public
    JSON path never accepts an FD or a caller-selected magic-link source.
    """
    source, destination = Path(source), Path(destination)
    if not source.is_absolute() or not destination.is_absolute():
        raise WorkspaceRefused("ABSOLUTE_ROOT_REQUIRED")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= 1 << 40:
        raise WorkspaceRefused("INVALID_BYTE_BUDGET")
    if isinstance(max_files, bool) or not isinstance(max_files, int) or not 1 <= max_files <= 1000000:
        raise WorkspaceRefused("INVALID_FILE_BUDGET")
    # Root admission is a protected operator decision. Refuse root aliases;
    # untrusted descendants are subsequently opened only through pinned FDs.
    if (source_fd is None and source.resolve(strict=True) != source) or destination.parent.resolve(strict=True) != destination.parent:
        raise WorkspaceRefused("ROOT_ALIAS_REFUSED")
    if destination == source or destination.is_relative_to(source):
        raise WorkspaceRefused("DESTINATION_INSIDE_INPUT")
    excluded = set(exclude)
    if any(not isinstance(x, str) or x.startswith("/") or posixpath.normpath(x) != x or x in ("", ".", "..") or x.startswith("../") for x in excluded):
        raise WorkspaceRefused("INVALID_EXCLUSION")
    protected = set()
    protected_roots = []
    for item in protected_paths:
        path = Path(item).resolve(strict=True)
        info = path.stat()
        protected.add((info.st_dev, info.st_ino))
        protected_roots.append(path)
    if any(source == p or source.is_relative_to(p) for p in protected_roots):
        raise WorkspaceRefused("PROTECTED_INPUT_ROOT")
    if source_fd is not None and (type(source_fd) is not int or source_fd < 0):
        raise WorkspaceRefused("INVALID_PROTECTED_SOURCE_FD")
    root_fd = open_root(source) if source_fd is None else os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=source_fd)
    root_identity = os.fstat(root_fd)
    entries = []
    usage = {"files": 0, "bytes": 0}
    try:
        destination.mkdir(mode=0o700, exist_ok=False)
        sync_dir(destination.parent)

        def walk(directory, output, prefix):
            before = os.fstat(directory)
            names = sorted(os.listdir(directory))
            if checkpoint:
                checkpoint("listed", prefix, directory)
            for name in names:
                name.encode("utf-8", errors="strict")
                rel = name if not prefix else prefix + "/" + name
                if rel in excluded:
                    continue
                usage["files"] += 1
                if usage["files"] > max_files:
                    raise WorkspaceRefused("FILE_BUDGET_EXCEEDED")
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (info.st_dev, info.st_ino) in protected:
                    raise WorkspaceRefused("PROTECTED_INODE")
                mode = stat.S_IMODE(info.st_mode)
                if mode & 0o7000:
                    raise WorkspaceRefused("PRIVILEGED_MODE_REFUSED")
                entry = {"path": rel, "mode": mode, "device": info.st_dev, "inode": info.st_ino, "links": info.st_nlink}
                target = output / name
                if checkpoint:
                    checkpoint("observed", rel, directory)
                if stat.S_ISLNK(info.st_mode):
                    link = os.readlink(name, dir_fd=directory)
                    link.encode("utf-8", errors="strict")
                    if link.startswith("/"):
                        raise WorkspaceRefused("ESCAPING_SYMLINK")
                    # Defer links until the complete captured graph is resolved.
                    # normpath alone is unsafe across another symlink.
                    entry.update(kind="symlink", target=link)
                elif stat.S_ISDIR(info.st_mode):
                    child = beneath(directory, name, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        if stamp(os.fstat(child)) != stamp(info):
                            raise WorkspaceRefused("DIRECTORY_REPLACED")
                        target.mkdir(mode=0o700)
                        walk(child, target, rel)
                        # Keep staging traversable until deferred links exist.
                        # Exact captured modes are applied below, deepest first.
                    finally:
                        os.close(child)
                    entry.update(kind="directory")
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink != 1:
                        raise WorkspaceRefused("MULTILINK_INPUT")
                    if usage["bytes"] + info.st_size > max_bytes:
                        raise WorkspaceRefused("BYTE_BUDGET_EXCEEDED")
                    child = beneath(directory, name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        if stamp(os.fstat(child)) != stamp(info) or not stat.S_ISREG(os.fstat(child).st_mode):
                            raise WorkspaceRefused("FILE_REPLACED")
                        digest = hashlib.sha256()
                        count = 0
                        with target.open("xb") as output_file:
                            while True:
                                chunk = os.read(child, min(1024 * 1024, info.st_size - count + 1))
                                if not chunk:
                                    break
                                count += len(chunk)
                                if count > info.st_size or usage["bytes"] + count > max_bytes:
                                    raise WorkspaceRefused("FILE_GREW_DURING_CAPTURE")
                                digest.update(chunk)
                                output_file.write(chunk)
                                if checkpoint:
                                    checkpoint("read", rel, child)
                            output_file.flush()
                            os.fsync(output_file.fileno())
                        if count != info.st_size or stamp(os.fstat(child)) != stamp(info):
                            raise WorkspaceRefused("FILE_CHANGED_DURING_CAPTURE")
                        metadata_fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                        try:
                            os.fchmod(metadata_fd, mode & 0o777)
                            os.fsync(metadata_fd)
                        finally:
                            os.close(metadata_fd)
                        usage["bytes"] += count
                        entry.update(kind="file", bytes=count, sha256=digest.hexdigest())
                    finally:
                        os.close(child)
                else:
                    raise WorkspaceRefused("SPECIAL_INPUT_REFUSED")
                if stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stamp(info):
                    raise WorkspaceRefused("PATH_CHANGED_DURING_CAPTURE")
                entries.append(entry)
            if names != sorted(os.listdir(directory)) or stamp(os.fstat(directory)) != stamp(before):
                raise WorkspaceRefused("DIRECTORY_CHANGED_DURING_CAPTURE")

        walk(root_fd, destination, "")
        if stamp(os.stat(source, follow_symlinks=False) if source_fd is None else os.fstat(root_fd)) != stamp(root_identity):
            raise WorkspaceRefused("ROOT_CHANGED_DURING_CAPTURE")
        entries.sort(key=lambda item: item["path"])
        by_path = {entry["path"]: entry for entry in entries}
        for entry in entries:
            if entry["kind"] != "symlink":
                continue
            pending = entry["path"].split("/")
            resolved = []
            hops = 0
            while pending:
                part = pending.pop(0)
                if part in ("", "."):
                    continue
                if part == "..":
                    if not resolved:
                        raise WorkspaceRefused("COMPOSED_SYMLINK_ESCAPE")
                    resolved.pop()
                    continue
                current = "/".join(resolved + [part])
                if any(current == x or current.startswith(x + "/") for x in excluded):
                    raise WorkspaceRefused("LINK_TO_EXCLUDED_INPUT")
                target_entry = by_path.get(current)
                if target_entry and target_entry["kind"] == "symlink":
                    hops += 1
                    if hops > 40:
                        raise WorkspaceRefused("SYMLINK_CYCLE_OR_DEPTH")
                    pending = target_entry["target"].split("/") + pending
                else:
                    if pending and target_entry and target_entry["kind"] != "directory":
                        raise WorkspaceRefused("SYMLINK_NON_DIRECTORY_COMPONENT")
                    resolved.append(part)
        for entry in entries:
            if entry["kind"] == "symlink":
                target = destination / entry["path"]
                os.symlink(entry["target"], target)
                sync_dir(target.parent)
        for entry in sorted(entries, key=lambda item: item["path"].count("/"), reverse=True):
            if entry["kind"] == "directory":
                fd = os.open(destination / entry["path"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    os.fchmod(fd, entry["mode"])
                    os.fsync(fd)
                finally:
                    os.close(fd)
        mode = stat.S_IMODE(root_identity.st_mode)
        if mode & 0o7000:
            raise WorkspaceRefused("PRIVILEGED_ROOT_MODE_REFUSED")
        destination_fd = open_root(destination)
        try:
            os.fchmod(destination_fd, mode)
            os.fsync(destination_fd)
        finally:
            os.close(destination_fd)
        manifest = {"schema_version": 1, "source": str(source), "source_identity": {"device": root_identity.st_dev, "inode": root_identity.st_ino}, "root_mode": mode,
                    "entries": entries, "usage": usage, "excluded": sorted(excluded), "method": "pinned-openat2-independent-copy"}
        # The completion manifest is returned, not placed into the model's
        # writable workspace. The host must durably retain it before admission.
        return {"manifest": manifest, "digest": "sha256:" + hashlib.sha256(canonical(manifest)).hexdigest(),
                "content_ref": content_ref(manifest)}
    finally:
        os.close(root_fd)


def verify_content(root, manifest):
    """Read back exact captured paths/modes/bytes through pinned descriptors."""
    expected = {item["path"]: item for item in manifest["entries"]}
    children = {}
    for rel in expected:
        parent, _, leaf = rel.rpartition("/")
        children.setdefault(parent, []).append(leaf)
    def walk(fd, prefix):
        before = os.fstat(fd)
        if sorted(os.listdir(fd)) != sorted(children.get(prefix, [])):
            raise WorkspaceRefused("STAGED_MEMBERSHIP_CHANGED")
        for name in children.get(prefix, []):
            rel = name if not prefix else prefix + "/" + name
            item = expected[rel]
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_IMODE(info.st_mode) != item["mode"]:
                raise WorkspaceRefused("STAGED_MODE_CHANGED")
            if item["kind"] == "symlink":
                if not stat.S_ISLNK(info.st_mode) or os.readlink(name, dir_fd=fd) != item["target"]:
                    raise WorkspaceRefused("STAGED_LINK_CHANGED")
            else:
                child = beneath(fd, name, os.O_RDONLY | (os.O_DIRECTORY if item["kind"] == "directory" else os.O_NONBLOCK))
                try:
                    if stamp(info) != stamp(os.fstat(child)):
                        raise WorkspaceRefused("STAGED_PATH_CHANGED")
                    if item["kind"] == "directory":
                        if not stat.S_ISDIR(info.st_mode):
                            raise WorkspaceRefused("STAGED_KIND_CHANGED")
                        walk(child, rel)
                    else:
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != item["bytes"]:
                            raise WorkspaceRefused("STAGED_FILE_CHANGED")
                        hashed, count = hashlib.sha256(), 0
                        while True:
                            data = os.read(child, min(1 << 20, item["bytes"] - count + 1))
                            if not data:
                                break
                            count += len(data)
                            if count > item["bytes"]:
                                raise WorkspaceRefused("STAGED_FILE_GREW")
                            hashed.update(data)
                        if count != item["bytes"] or hashed.hexdigest() != item["sha256"] or stamp(info) != stamp(os.fstat(child)):
                            raise WorkspaceRefused("STAGED_BYTES_CHANGED")
                finally:
                    os.close(child)
            if stamp(info) != stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)):
                raise WorkspaceRefused("STAGED_PATH_CHANGED")
        if stamp(before) != stamp(os.fstat(fd)):
            raise WorkspaceRefused("STAGED_DIRECTORY_CHANGED")
    if stat.S_IMODE(os.fstat(root).st_mode) != manifest["root_mode"]:
        raise WorkspaceRefused("STAGED_ROOT_MODE_CHANGED")
    walk(root, "")


RENAME_NOREPLACE, RENAME_EXCHANGE = 1, 2


def renameat2(directory, old, new, flags):
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(316, directory, ctypes.c_char_p(os.fsencode(old)), directory, ctypes.c_char_p(os.fsencode(new)), flags)
    if result < 0:
        code = ctypes.get_errno()
        raise WorkspaceRefused(f"RENAME_REFUSED:{errno.errorcode.get(code, code)}")


def identity(entry):
    """Portable content identity of one manifest entry (no inode/device)."""
    if entry is None:
        return None
    if entry["kind"] == "file":
        return ("file", entry["mode"], entry["bytes"], entry["sha256"])
    if entry["kind"] == "symlink":
        return ("symlink", entry["target"])
    return ("directory", entry["mode"])


HOLD = re.compile(r"\.cwk-publish-[0-9a-f]{16}-[0-9a-f]{8}")


def fixed(info):
    """Identity that a rename does not change (rename updates ctime)."""
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns)


def scan_target(root, excluded, max_files, max_bytes):
    """Current target content through pinned FDs; special files are never content.
    Publication temporaries left by a crash are reported separately: the real
    paths alone decide state, so they are always disposable."""
    found, stamps, holds, usage = {}, {}, [], {"files": 0, "bytes": 0}

    def walk(fd, prefix):
        for name in sorted(os.listdir(fd)):
            rel = name if not prefix else prefix + "/" + name
            if rel in excluded:
                continue
            if HOLD.fullmatch(name):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    holds.append((rel, fixed(info)))
                    continue
            usage["files"] += 1
            if usage["files"] > max_files:
                raise WorkspaceRefused("FILE_BUDGET_EXCEEDED")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            stamps[rel] = fixed(info)
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                found[rel] = ("symlink", os.readlink(name, dir_fd=fd))
            elif stat.S_ISDIR(info.st_mode):
                found[rel] = ("directory", mode)
                child = beneath(fd, name, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    walk(child, rel)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                usage["bytes"] += info.st_size
                if usage["bytes"] > max_bytes:
                    raise WorkspaceRefused("BYTE_BUDGET_EXCEEDED")
                child = beneath(fd, name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    digest = hashlib.sha256()
                    while True:
                        chunk = os.read(child, 1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                    if stamp(os.fstat(child)) != stamp(info):
                        raise WorkspaceRefused("TARGET_CHANGED_DURING_SCAN")
                finally:
                    os.close(child)
                found[rel] = ("file", mode, info.st_size, digest.hexdigest())
            else:
                found[rel] = ("special", stat.S_IFMT(info.st_mode), info.st_nlink)
    walk(root, "")
    return found, stamps, holds


def open_parent(root, rel):
    """Open the parent directory of rel beneath root, one pinned component at a time."""
    parts = rel.split("/")
    fd = os.dup(root)
    try:
        for part in parts[:-1]:
            child = beneath(fd, part, os.O_RDONLY | os.O_DIRECTORY)
            os.close(fd)
            fd = child
        return fd, parts[-1]
    except BaseException:
        os.close(fd)
        raise


def apply_output(target, staged, input_manifest, output_manifest, max_files, max_bytes):
    """Publish accepted output bytes over an exact preimage, never merging.

    Every current path must equal its input (to change) or its output (already
    published); anything else is a conflict and nothing is written. A rerun
    after a crash derives the same decision from bytes. Replacement uses
    RENAME_EXCHANGE and verifies the displaced bytes are the scanned preimage,
    swapping back otherwise; creation uses RENAME_NOREPLACE.
    """
    for manifest in (input_manifest, output_manifest):
        if not isinstance(manifest, dict) or not isinstance(manifest.get("entries"), list):
            raise WorkspaceRefused("INVALID_PUBLICATION_MANIFEST")
    if sorted(input_manifest.get("excluded", [])) != sorted(output_manifest.get("excluded", [])):
        raise WorkspaceRefused("PUBLICATION_EXCLUSION_CHANGED")
    excluded = set(input_manifest.get("excluded", []))
    inp = {e["path"]: identity(e) for e in input_manifest["entries"]}
    out = {e["path"]: identity(e) for e in output_manifest["entries"]}
    out_entries = {e["path"]: e for e in output_manifest["entries"]}
    root = open_root(target)
    staged_root = open_root(staged)
    try:
        current, stamps, holds = scan_target(root, excluded, max_files, max_bytes)
        root_mode = stat.S_IMODE(os.fstat(root).st_mode)
        changes, conflicts = [], []
        for path in sorted(set(inp) | set(out) | set(current)):
            have = current.get(path)
            if have == out.get(path):
                continue
            if have == inp.get(path):
                changes.append(path)
            else:
                conflicts.append(path)
        if root_mode not in (input_manifest["root_mode"], output_manifest["root_mode"]):
            conflicts.append("")
        if conflicts:
            return {"status": "conflict", "conflict_count": len(conflicts), "conflicts": conflicts[:64]}

        def displaced_matches(fd, name, path):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            # A directory's own stamp changes as its children are removed;
            # rmdir itself refuses any directory that is not empty.
            if stat.S_ISDIR(info.st_mode):
                return (info.st_dev, info.st_ino) == stamps[path][:2]
            return fixed(info) == stamps[path]

        for path, mark in holds:
            fd, name = open_parent(root, path)
            try:
                if fixed(os.stat(name, dir_fd=fd, follow_symlinks=False)) == mark:
                    os.unlink(name, dir_fd=fd)
                    os.fsync(fd)
            finally:
                os.close(fd)

        def temp_name(name):
            return ".cwk-publish-" + os.urandom(8).hex() + "-" + hashlib.sha256(name.encode()).hexdigest()[:8]

        # Removals and kind changes, deepest first; displaced bytes are verified.
        for path in sorted(changes, key=lambda p: p.count("/"), reverse=True):
            have, want = current.get(path), out.get(path)
            if have is None or want is not None and have[0] == want[0] and have[0] != "directory":
                continue
            if want is not None and have[0] == want[0] == "directory":
                continue
            fd, name = open_parent(root, path)
            try:
                if not displaced_matches(fd, name, path):
                    raise WorkspaceRefused("TARGET_CHANGED_DURING_PUBLICATION")
                if have[0] == "directory":
                    os.rmdir(name, dir_fd=fd)
                else:
                    hold = temp_name(name)
                    renameat2(fd, name, hold, RENAME_NOREPLACE)
                    if fixed(os.stat(hold, dir_fd=fd, follow_symlinks=False)) != stamps[path]:
                        renameat2(fd, hold, name, RENAME_NOREPLACE)
                        raise WorkspaceRefused("TARGET_CHANGED_DURING_PUBLICATION")
                    os.unlink(hold, dir_fd=fd)
                os.fsync(fd)
            finally:
                os.close(fd)
        # Creations and replacements, shallowest first.
        for path in sorted(changes, key=lambda p: (p.count("/"), p)):
            want = out.get(path)
            if want is None:
                continue
            have = current.get(path)
            if have is not None and have[0] != want[0]:
                have = None
            fd, name = open_parent(root, path)
            try:
                if want[0] == "directory":
                    if have is None:
                        os.mkdir(name, 0o700, dir_fd=fd)
                    continue
                staged_fd, staged_name = open_parent(staged_root, path)
                hold = temp_name(name)
                try:
                    if want[0] == "symlink":
                        os.symlink(want[1], hold, dir_fd=fd)
                    else:
                        source = beneath(staged_fd, staged_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        try:
                            written = os.open(hold, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
                            try:
                                digest, count = hashlib.sha256(), 0
                                while True:
                                    chunk = os.read(source, 1024 * 1024)
                                    if not chunk:
                                        break
                                    count += len(chunk)
                                    if count > out_entries[path]["bytes"]:
                                        raise WorkspaceRefused("STAGED_FILE_GREW")
                                    digest.update(chunk)
                                    os.write(written, chunk)
                                if count != out_entries[path]["bytes"] or digest.hexdigest() != out_entries[path]["sha256"]:
                                    raise WorkspaceRefused("STAGED_BYTES_CHANGED")
                                os.fchmod(written, want[1])
                                os.fsync(written)
                            finally:
                                os.close(written)
                        finally:
                            os.close(source)
                    if have is None:
                        renameat2(fd, hold, name, RENAME_NOREPLACE)
                    else:
                        renameat2(fd, hold, name, RENAME_EXCHANGE)
                        if fixed(os.stat(hold, dir_fd=fd, follow_symlinks=False)) != stamps[path]:
                            renameat2(fd, hold, name, RENAME_EXCHANGE)
                            raise WorkspaceRefused("TARGET_CHANGED_DURING_PUBLICATION")
                        os.unlink(hold, dir_fd=fd)
                    hold = None
                finally:
                    if hold is not None:
                        try:
                            os.unlink(hold, dir_fd=fd)
                        except FileNotFoundError:
                            pass
                    os.close(staged_fd)
                os.fsync(fd)
            finally:
                os.close(fd)
        # Exact directory modes, deepest first, then the root.
        for path in sorted((p for p in changes if out.get(p) and out[p][0] == "directory"), key=lambda p: p.count("/"), reverse=True):
            fd, name = open_parent(root, path)
            try:
                child = beneath(fd, name, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fchmod(child, out[path][1])
                    os.fsync(child)
                finally:
                    os.close(child)
            finally:
                os.close(fd)
        if root_mode != output_manifest["root_mode"]:
            os.fchmod(root, output_manifest["root_mode"])
        os.fsync(root)
        final, _, _ = scan_target(root, excluded, max_files, max_bytes)
        if final != out or stat.S_IMODE(os.fstat(root).st_mode) != output_manifest["root_mode"]:
            raise WorkspaceRefused("PUBLICATION_RESULT_MISMATCH")
        return {"status": "applied" if changes else "unchanged", "changed": len(changes), "paths": changes[:64]}
    finally:
        os.close(staged_root)
        os.close(root)


def content_manifest(manifest):
    """Portable captured content; full physical source provenance is retained separately."""
    return {name: ([{key: value for key, value in entry.items() if key not in ("device", "inode", "links")} for entry in value]
                   if name == "entries" else value)
            for name, value in manifest.items() if name not in ("source", "source_identity")}


def content_ref(manifest):
    return "sha256:" + hashlib.sha256(canonical(content_manifest(manifest))).hexdigest()


def main():
    raw = sys.stdin.buffer.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise WorkspaceRefused("REQUEST_TOO_LARGE")
    value = json.loads(raw)
    if isinstance(value, dict) and value.get("action") == "verify":
        if set(value) != {"action", "source", "manifest"}:
            raise WorkspaceRefused("INVALID_VERIFY_REQUEST")
        root = open_root(value["source"])
        try:
            verify_content(root, value["manifest"])
        finally:
            os.close(root)
        print(json.dumps({"status": "verified", "content_ref": content_ref(value["manifest"])}))
        return
    if isinstance(value, dict) and value.get("action") == "apply":
        if set(value) != {"action", "target", "staged", "input_manifest", "output_manifest", "max_files", "max_bytes"}:
            raise WorkspaceRefused("INVALID_APPLY_REQUEST")
        for name in ("target", "staged"):
            path = value[name]
            if not isinstance(path, str) or not path.startswith("/") or posixpath.normpath(path) != path or Path(path).resolve(strict=True) != Path(path):
                raise WorkspaceRefused("ROOT_ALIAS_REFUSED")
        if value["target"] == value["staged"] or Path(value["staged"]).is_relative_to(value["target"]) or Path(value["target"]).is_relative_to(value["staged"]):
            raise WorkspaceRefused("PUBLICATION_ROOTS_OVERLAP")
        for name in ("max_files", "max_bytes"):
            if isinstance(value[name], bool) or not isinstance(value[name], int) or not 1 <= value[name] <= 1 << 40:
                raise WorkspaceRefused("INVALID_BUDGET")
        result = apply_output(value["target"], value["staged"], value["input_manifest"], value["output_manifest"], value["max_files"], value["max_bytes"])
        sys.stdout.buffer.write(canonical(result) + b"\n")
        return
    if len(raw) > 1024 * 1024:
        raise WorkspaceRefused("REQUEST_TOO_LARGE")
    allowed = {"source", "destination", "max_bytes", "max_files", "protected_paths", "exclude"}
    if not isinstance(value, dict) or not {"source", "destination"} <= value.keys() or value.keys() - allowed:
        raise WorkspaceRefused("INVALID_REQUEST")
    result = snapshot(**value)
    sys.stdout.buffer.write(canonical(result) + b"\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # No source contents or credentials in errors; no successful manifest
        # is emitted for a partial copy.
        print(json.dumps({"status": "refused", "error": type(error).__name__, "reason": str(error)[:256]}), file=sys.stderr)
        raise SystemExit(1)
