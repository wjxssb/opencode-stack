#!/usr/bin/env python3
"""Finite protected profile-volume preparation; never a scheduler or supervisor.

The operator supplies roots/size/identity and trusted guardian argv. `run` pins a
root-owned preallocated image, locks it, refuses any extant loop holder, mounts
only in a new private namespace, drops credentials and execs that guardian.
The guardian MUST retain CWK_PROFILE_VOLUME_LOCK_FD until exact descendant drain
and MUST NOT pass it (or these host paths) into an executor. Its process identity
is unchanged by exec. A surviving mount independently prevents a second run even
if a crashed guardian lost its lock. No force detach, fsck, resize or fallback.
"""
import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import time
import uuid

MIN_BYTES = 32 << 20
MAX_BYTES = 64 << 30
LAYOUT = ("work", "state", "home", "tmp", "run")
CLEAN_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
LIBC = ctypes.CDLL(None, use_errno=True)


class VolumeRefused(ValueError):
    pass


class LoopInfo(ctypes.Structure):
    _fields_ = [("device", ctypes.c_uint64), ("inode", ctypes.c_uint64),
                ("rdevice", ctypes.c_uint64), ("offset", ctypes.c_uint64),
                ("sizelimit", ctypes.c_uint64), ("number", ctypes.c_uint32),
                ("encrypt_type", ctypes.c_uint32), ("encrypt_key_size", ctypes.c_uint32),
                ("flags", ctypes.c_uint32), ("file_name", ctypes.c_ubyte * 64),
                ("crypt_name", ctypes.c_ubyte * 64), ("encrypt_key", ctypes.c_ubyte * 32),
                ("init", ctypes.c_uint64 * 2)]


class LoopConfig(ctypes.Structure):
    _fields_ = [("fd", ctypes.c_uint32), ("block_size", ctypes.c_uint32),
                ("info", LoopInfo), ("reserved", ctypes.c_uint64 * 8)]


class OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


def refuse_os(label):
    code = ctypes.get_errno()
    raise VolumeRefused(label + ":" + errno.errorcode.get(code, str(code)))


def root_only():
    if os.geteuid() != 0:
        raise VolumeRefused("PROTECTED_OPERATOR_ROOT_REQUIRED")
    if os.uname().machine != "x86_64":
        raise VolumeRefused("UNQUALIFIED_PLATFORM")
    os.umask(0o077)


def root_path(path):
    if not isinstance(path, str) or not path.startswith("/") or os.path.normpath(path) != path or path in ("/", "/tmp", "/home", "/root"):
        raise VolumeRefused("INVALID_VOLUME_ROOT")
    how = OpenHow(os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, 0, 0x02 | 0x04)
    result = LIBC.syscall(437, -100, ctypes.c_char_p(os.fsencode(path)), ctypes.byref(how), ctypes.sizeof(how))
    if result < 0:
        refuse_os("VOLUME_ROOT_OPEN_REFUSED")
    return result


def protected(info, *, directory=False):
    if info.st_uid != 0 or (info.st_mode & (0o022 if directory else 0o077)) or (not directory and info.st_nlink != 1):
        raise VolumeRefused("UNPROTECTED_VOLUME_OBJECT")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise VolumeRefused("INVALID_VOLUME_OBJECT")


def open_leaf(directory, name, flags=os.O_RDONLY):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        protected(os.fstat(fd))
        return fd
    except BaseException:
        os.close(fd)
        raise


def inspect(directory):
    protected(os.fstat(directory), directory=True)
    manifest_fd = open_leaf(directory, "manifest.json")
    with os.fdopen(manifest_fd) as stream:
        data = stream.read(16385)
    if len(data) > 16384:
        raise VolumeRefused("OVERSIZE_VOLUME_MANIFEST")
    manifest = json.loads(data)
    if set(manifest) != {"schema_version", "volume_id", "capacity_bytes", "uid", "gid", "image_device", "image_inode", "layout"} or manifest["schema_version"] != 1 or manifest["layout"] != list(LAYOUT):
        raise VolumeRefused("INVALID_VOLUME_MANIFEST")
    validate_size(manifest["capacity_bytes"])
    validate_owner(manifest["uid"], manifest["gid"])
    if str(uuid.UUID(manifest["volume_id"])) != manifest["volume_id"]:
        raise VolumeRefused("INVALID_VOLUME_ID")
    image = open_leaf(directory, "image.ext4", os.O_RDWR)
    info = os.fstat(image)
    if (info.st_dev, info.st_ino, info.st_size) != (manifest["image_device"], manifest["image_inode"], manifest["capacity_bytes"]) or info.st_blocks * 512 < info.st_size:
        os.close(image)
        raise VolumeRefused("VOLUME_IMAGE_IDENTITY_OR_ALLOCATION_CHANGED")
    return manifest, image


def validate_size(size):
    if type(size) is not int or not MIN_BYTES <= size <= MAX_BYTES or size % (1 << 20):
        raise VolumeRefused("INVALID_VOLUME_CAPACITY")


def validate_owner(uid, gid):
    if type(uid) is not int or type(gid) is not int or not 1 <= uid <= 2147483647 or not 1 <= gid <= 2147483647:
        raise VolumeRefused("INVALID_GUARDIAN_IDENTITY")


def create(path, size, uid, gid):
    root_only()
    validate_size(size)
    validate_owner(uid, gid)
    parent, name = os.path.split(path)
    if not name or name in (".", "..") or os.path.normpath(path) != path:
        raise VolumeRefused("INVALID_VOLUME_ROOT")
    parent_fd = root_path(parent)
    try:
        os.mkdir(name, 0o711, dir_fd=parent_fd)
        directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
        os.fchmod(directory, 0o711)
        try:
            image = os.open("image.ext4", os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                # Reserve the complete capacity now. Sparse/unbounded fallback is forbidden.
                os.posix_fallocate(image, 0, size)
                volume_id = str(uuid.uuid4())
                result = subprocess.run(["/usr/sbin/mkfs.ext4", "-q", "-F", "-m", "0", "-U", volume_id,
                                         "-E", "nodiscard,lazy_itable_init=0,lazy_journal_init=0", f"/proc/self/fd/{image}"],
                                        pass_fds=(image,), env=CLEAN_ENV, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                if result.returncode:
                    raise VolumeRefused("VOLUME_FORMAT_REFUSED")
                os.fsync(image)
                info = os.fstat(image)
                if info.st_size != size or info.st_blocks * 512 < size:
                    raise VolumeRefused("VOLUME_NOT_FULLY_ALLOCATED")
                manifest = {"schema_version": 1, "volume_id": volume_id, "capacity_bytes": size,
                            "uid": uid, "gid": gid, "image_device": info.st_dev, "image_inode": info.st_ino, "layout": list(LAYOUT)}
            finally:
                os.close(image)
            lock = os.open("guardian.lock", os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            os.fsync(lock)
            os.close(lock)
            os.mkdir("root", 0o755, dir_fd=directory)
            os.chmod("root", 0o755, dir_fd=directory)
            meta = os.open("manifest.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(meta, "w") as stream:
                json.dump(manifest, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
            os.fsync(parent_fd)
            return manifest
        finally:
            os.close(directory)
    finally:
        os.close(parent_fd)
    # Any failed create deliberately leaves a quarantined incomplete directory.


def lock_volume(directory):
    lock = open_leaf(directory, "guardian.lock", os.O_RDWR)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except OSError as error:
        os.close(lock)
        if error.errno in (errno.EAGAIN, errno.EACCES):
            raise VolumeRefused("VOLUME_GUARDIAN_BUSY") from error
        raise


def assert_no_loop(image):
    """Compare kernel backing device/inode, not path strings or a stale PID."""
    source = os.fstat(image)
    entries = list(Path("/sys/block").glob("loop*"))
    if len(entries) > 65536:
        raise VolumeRefused("VOLUME_HOLDER_CENSUS_UNBOUNDED")
    for entry in entries:
        if not re.fullmatch(r"loop[0-9]+", entry.name):
            raise VolumeRefused("VOLUME_HOLDER_UNKNOWN")
        try:
            fd = os.open("/dev/" + entry.name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        except OSError as error:
            raise VolumeRefused("VOLUME_HOLDER_UNKNOWN") from error
        try:
            buffer = bytearray(ctypes.sizeof(LoopInfo))
            try:
                fcntl.ioctl(fd, 0x4C05, buffer, True)
            except OSError as error:
                if error.errno == errno.ENXIO:
                    continue
                raise VolumeRefused("VOLUME_HOLDER_UNKNOWN") from error
            info = LoopInfo.from_buffer_copy(buffer)
            if (info.device, info.inode) == (source.st_dev, source.st_ino):
                raise VolumeRefused("VOLUME_MOUNT_HOLDER_UNRECONCILED")
        finally:
            os.close(fd)


RECLAIM_KEYS = {"schema_version", "volume_id", "capacity_bytes", "image_device", "image_inode"}


def read_reclaimed(directory):
    try:
        fd = open_leaf(directory, "reclaimed.json")
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as stream:
        data = stream.read(4097)
    if len(data) > 4096:
        raise VolumeRefused("OVERSIZE_RECLAIM_RECORD")
    record = json.loads(data)
    if not isinstance(record, dict) or set(record) != RECLAIM_KEYS or record["schema_version"] != 1:
        raise VolumeRefused("INVALID_RECLAIM_RECORD")
    return record


def reclaim(path, volume_id):
    """Release the finite image of a settled volume whose retirement cwkd already recorded.

    Holds the exclusive guardian lock and refuses any loop holder of the exact image. The
    manifest stays; a reclaimed.json record is written before the unlink, so a repeated call
    after any interruption completes or reports the same result. A reclaimed volume can never
    run again: inspect() refuses the missing image. No force detach, no other file removed."""
    root_only()
    if not isinstance(volume_id, str) or str(uuid.UUID(volume_id)) != volume_id:
        raise VolumeRefused("INVALID_VOLUME_ID")
    directory = root_path(path)
    try:
        protected(os.fstat(directory), directory=True)
        record = read_reclaimed(directory)
        if record is not None and record["volume_id"] != volume_id:
            raise VolumeRefused("RECLAIM_VOLUME_CHANGED")
        try:
            os.stat("image.ext4", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if record is None:
                raise VolumeRefused("VOLUME_IMAGE_MISSING")
            return {**record, "status": "reclaimed"}
        manifest, image = inspect(directory)
        try:
            if manifest["volume_id"] != volume_id:
                raise VolumeRefused("RECLAIM_VOLUME_CHANGED")
            lock = lock_volume(directory)
            try:
                assert_no_loop(image)
                info = os.fstat(image)
                expected = {"schema_version": 1, "volume_id": volume_id, "capacity_bytes": manifest["capacity_bytes"],
                            "image_device": info.st_dev, "image_inode": info.st_ino}
                if record is None:
                    fd = os.open("reclaimed.json.tmp", os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
                    with os.fdopen(fd, "w") as stream:
                        json.dump(expected, stream, sort_keys=True)
                        stream.write("\n")
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.rename("reclaimed.json.tmp", "reclaimed.json", src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                elif record != expected:
                    raise VolumeRefused("RECLAIM_RECORD_CHANGED")
                current = os.stat("image.ext4", dir_fd=directory, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise VolumeRefused("VOLUME_IMAGE_IDENTITY_OR_ALLOCATION_CHANGED")
                os.unlink("image.ext4", dir_fd=directory)
                os.fsync(directory)
                return {**expected, "status": "reclaimed"}
            finally:
                os.close(lock)
        finally:
            os.close(image)
    finally:
        os.close(directory)


def new_loop(image, readonly=False):
    control = os.open("/dev/loop-control", os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        # A different unrelated operator may allocate the offered number first.
        for _ in range(16):
            number = fcntl.ioctl(control, 0x4C82)
            device = "/dev/loop" + str(number)
            loop = os.open(device, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
            config = LoopConfig()
            config.fd = image
            config.info.flags = 4 | (1 if readonly else 0)  # AUTOCLEAR + optional READ_ONLY atomically.
            try:
                fcntl.ioctl(loop, 0x4C0A, bytes(config))
                return device, loop
            except OSError as error:
                os.close(loop)
                if error.errno != errno.EBUSY:
                    raise
        raise VolumeRefused("VOLUME_LOOP_ALLOCATION_BUSY")
    finally:
        os.close(control)


def mount_call(source, target, kind, flags, data):
    args = [None if x is None else os.fsencode(x) for x in (source, target, kind)]
    if LIBC.mount(ctypes.c_char_p(args[0]), ctypes.c_char_p(args[1]), ctypes.c_char_p(args[2]), ctypes.c_ulong(flags), ctypes.c_char_p(None if data is None else os.fsencode(data))) != 0:
        refuse_os("PRIVATE_VOLUME_MOUNT_REFUSED:" + (kind or "propagation"))


def readonly_images(value, uid):
    """Operator-only sealed payloads; no worker path or filesystem fallback."""
    if not isinstance(value, list) or len(value) > 16:
        raise VolumeRefused("READONLY_IMAGE_LIMIT")
    selected = []
    names = set()
    try:
        for image in value:
            if not isinstance(image, dict) or set(image) != {"name", "source", "sha256", "bytes"}:
                raise VolumeRefused("READONLY_IMAGE_INVALID")
            name, source, sha, size = (image[k] for k in ("name", "source", "sha256", "bytes"))
            if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or name in names or not isinstance(source, str) or not source.startswith("/") or os.path.normpath(source) != source or len(source) > 4096 or "\0" in source or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha) or type(size) is not int or not 96 <= size <= (1 << 30):
                raise VolumeRefused("READONLY_IMAGE_INVALID")
            names.add(name)
            how = OpenHow(os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK, 0, 0x02 | 0x04)
            fd = LIBC.syscall(437, -100, ctypes.c_char_p(os.fsencode(source)), ctypes.byref(how), ctypes.sizeof(how))
            if fd < 0:
                refuse_os("READONLY_IMAGE_OPEN_REFUSED")
            selected.append((image, fd))
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_uid not in (0, uid) or before.st_mode & 0o222 or before.st_nlink != 1 or before.st_size != size:
                raise VolumeRefused("READONLY_IMAGE_UNSEALED")
            digest = hashlib.sha256()
            for offset in range(0, size, 1 << 20):
                data = os.pread(fd, min(1 << 20, size - offset), offset)
                if len(data) != min(1 << 20, size - offset):
                    raise VolumeRefused("READONLY_IMAGE_TRUNCATED")
                digest.update(data)
            after = os.fstat(fd)
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or digest.hexdigest() != sha or os.pread(fd, 4, 0) != b"hsqs":
                raise VolumeRefused("READONLY_IMAGE_CHANGED")
        return selected
    except BaseException:
        for _, fd in selected:
            os.close(fd)
        raise


def mount_readonly_images(root, selected, uid, gid):
    """Only inside the already-private namespace; no detach/global mount."""
    if not selected:
        return
    os.makedirs(root + "/readonly", mode=0o700, exist_ok=True)
    parent = os.open(root + "/readonly", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchown(parent, uid, gid)
        os.fchmod(parent, 0o700)
        for image, fd in selected:
            try:
                os.mkdir(image["name"], 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            point = os.open(image["name"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            try:
                if os.listdir(point):
                    raise VolumeRefused("READONLY_IMAGE_TARGET_NOT_EMPTY")
                device, loop = new_loop(fd, readonly=True)
                try:
                    mount_call(device, f"/proc/self/fd/{point}", "squashfs", 1 | 2 | 4, None)
                finally:
                    os.close(loop)
            finally:
                os.close(point)
        os.fsync(parent)
    finally:
        os.close(parent)


def pin_workspace(path, pid, boot_id, start_ticks, expected=None, clone=False):
    """Only an exact live original guardian can lend its already-mounted work.
    Never mount the original ext4 twice, and never follow a worker-chosen path."""
    if type(pid) is not int or pid < 1 or not isinstance(start_ticks, str) or not re.fullmatch(r"[0-9]{1,24}", start_ticks):
        raise VolumeRefused("SHARED_WORKSPACE_OWNER")
    if Path("/proc/sys/kernel/random/boot_id").read_text().strip() != boot_id:
        raise VolumeRefused("SHARED_WORKSPACE_BOOT_CHANGED")
    directory = root_path(path)
    manifest, image = inspect(directory)
    os.close(directory)
    os.close(image)
    pidfd = os.pidfd_open(pid)
    work = None
    leaves = {}
    def identity():
        text = Path(f"/proc/{pid}/stat").read_text()
        fields = text[text.rfind(")") + 2:].split()
        if fields[19] != start_ticks or fields[0] == "Z" or os.stat(f"/proc/{pid}").st_uid != manifest["uid"] or select.select([pidfd], [], [], 0)[0]:
            raise VolumeRefused("SHARED_WORKSPACE_OWNER_CHANGED")
        return os.readlink(f"/proc/{pid}/ns/mnt")
    try:
        namespace = identity()
        # Proc root is the one intentional magic-link traversal, anchored to the
        # checked pidfd. Every component inside that root is then NO_SYMLINKS.
        root = os.open(f"/proc/{pid}/root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            how = OpenHow(os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, 0, 0x02 | 0x04)
            work = LIBC.syscall(437, root, ctypes.c_char_p(os.fsencode(path.lstrip("/") + "/root/work")), ctypes.byref(how), ctypes.sizeof(how))
            if work < 0:
                work = None
                refuse_os("SHARED_WORKSPACE_OPEN")
        finally:
            os.close(root)
        info = os.fstat(work)
        if info.st_uid != manifest["uid"] or not stat.S_ISDIR(info.st_mode):
            raise VolumeRefused("SHARED_WORKSPACE_DIRECTORY")
        loop_name = os.path.basename(os.path.realpath(f"/sys/dev/block/{os.major(info.st_dev)}:{os.minor(info.st_dev)}"))
        if not re.fullmatch(r"loop[0-9]+", loop_name):
            raise VolumeRefused("SHARED_WORKSPACE_NOT_VOLUME")
        loop = os.open("/dev/" + loop_name, os.O_RDONLY | os.O_CLOEXEC)
        try:
            data = bytearray(ctypes.sizeof(LoopInfo)); fcntl.ioctl(loop, 0x4C05, data, True)
            backing = LoopInfo.from_buffer(data)
            if (backing.device, backing.inode) != (manifest["image_device"], manifest["image_inode"]):
                raise VolumeRefused("SHARED_WORKSPACE_VOLUME_CHANGED")
        finally:
            os.close(loop)
        if identity() != namespace:
            raise VolumeRefused("SHARED_WORKSPACE_NAMESPACE_CHANGED")
        root = os.open(f"/proc/{pid}/root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for kind in ("imports", "exports"):
                how = OpenHow(os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, 0, 0x02 | 0x04)
                fd = LIBC.syscall(437, root, ctypes.c_char_p(os.fsencode(path.lstrip("/") + "/root/state/document-" + kind)), ctypes.byref(how), ctypes.sizeof(how))
                if fd < 0:
                    refuse_os("SHARED_DATA_OPEN")
                leaves[kind] = fd
                leaf = os.fstat(fd)
                if leaf.st_dev != info.st_dev or leaf.st_uid != manifest["uid"] or not stat.S_ISDIR(leaf.st_mode):
                    raise VolumeRefused("SHARED_DATA_DIRECTORY")
        finally:
            os.close(root)
        result = {"schema_version": 1, "guardian_pid": pid, "boot_id": boot_id, "start_ticks": start_ticks, "mount_namespace": namespace,
                  "volume_root": path, "volume_ref": manifest["volume_id"], "capacity_bytes": manifest["capacity_bytes"], "device": str(info.st_dev), "inode": str(info.st_ino),
                  **{kind: {"device": str(os.fstat(fd).st_dev), "inode": str(os.fstat(fd).st_ino)} for kind, fd in leaves.items()}}
        if expected is not None and result != expected:
            raise VolumeRefused("SHARED_WORKSPACE_DESCRIPTOR_CHANGED")
        if clone:
            saved_ns = os.open("/proc/self/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
            source_ns = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
            try:
                if LIBC.setns(source_ns, 0x00020000) != 0:
                    refuse_os("SHARED_WORKSPACE_ENTER_NAMESPACE")
                try:
                    # open_tree requires the source mount in the calling mount
                    # namespace. This read-only visit makes a detached clone;
                    # it never attaches/remounts anything in the source domain.
                    for kind in ("work", "imports", "exports"):
                        original = work if kind == "work" else leaves[kind]
                        tree = LIBC.syscall(428, original, ctypes.c_char_p(b""), 1 | os.O_CLOEXEC | 0x1000)
                        if tree < 0:
                            refuse_os("SHARED_WORKSPACE_CLONE")
                        os.close(original)
                        if kind == "work": work = tree
                        else: leaves[kind] = tree
                finally:
                    if LIBC.setns(saved_ns, 0x00020000) != 0:
                        refuse_os("SHARED_WORKSPACE_RESTORE_NAMESPACE")
            finally:
                os.close(source_ns)
                os.close(saved_ns)
            if identity() != namespace:
                raise VolumeRefused("SHARED_WORKSPACE_OWNER_CHANGED")
        return result, {"work": work, **leaves}, pidfd
    except BaseException:
        if work is not None:
            os.close(work)
        for fd in leaves.values():
            os.close(fd)
        os.close(pidfd)
        raise


def run(path, argv, images=None, shared=None):
    root_only()
    if not argv or not argv[0].startswith("/") or len(argv) > 256 or any("\0" in a or len(a) > 65536 for a in argv):
        raise VolumeRefused("INVALID_PROTECTED_GUARDIAN_COMMAND")
    directory = root_path(path)
    manifest, image = inspect(directory)
    workspace = None
    if shared is not None:
        if not isinstance(shared, dict) or set(shared) != {"schema_version", "guardian_pid", "boot_id", "start_ticks", "mount_namespace", "volume_root", "volume_ref", "capacity_bytes", "device", "inode", "imports", "exports"} or shared["volume_root"] == path:
            raise VolumeRefused("SHARED_WORKSPACE_DESCRIPTOR")
        workspace = pin_workspace(shared["volume_root"], shared["guardian_pid"], shared["boot_id"], shared["start_ticks"], shared, clone=True)
    sealed = readonly_images([] if images is None else images, manifest["uid"])
    lock = lock_volume(directory)
    assert_no_loop(image)
    point = os.open("root", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    protected(os.fstat(point), directory=True)
    if os.listdir(point):
        raise VolumeRefused("UNMOUNTED_VOLUME_TARGET_NOT_EMPTY")
    prior_namespace = os.readlink("/proc/self/ns/mnt")
    if LIBC.unshare(0x00020000) != 0:  # CLONE_NEWNS: never alter caller namespace.
        refuse_os("PRIVATE_MOUNT_NAMESPACE_REFUSED")
    mount_call(None, "/", None, 16384 | (1 << 18), None)  # REC | PRIVATE
    # A pre-unshare directory FD refers to the old mount object; mounting on its
    # /proc FD path would either fail or target the wrong namespace. Reopen in
    # the new namespace and require the exact already admitted inode identities.
    identities = [(os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in (directory, point)]
    os.close(point)
    os.close(directory)
    directory = root_path(path)
    point = os.open("root", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    if [(os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in (directory, point)] != identities:
        raise VolumeRefused("VOLUME_ROOT_CHANGED_DURING_NAMESPACE_SETUP")
    device, loop = new_loop(image)
    try:
        mount_call(device, f"/proc/self/fd/{point}", "ext4", 2 | 4, "errors=remount-ro")  # NOSUID | NODEV, work remains executable.
    finally:
        os.close(loop)  # Mounted superblock retains AUTOCLEAR device until last mount is gone.
        os.close(image)
        os.close(point)
    mounted = os.open("root", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        if os.fstat(mounted).st_uid not in (0, manifest["uid"]):
            raise VolumeRefused("VOLUME_ROOT_OWNER_CHANGED")
        # Only the guardian sees this parent; executor binds select layout roots.
        # Workspace publication needs same-filesystem atomic directory exchange.
        os.fchown(mounted, manifest["uid"], manifest["gid"])
        os.fchmod(mounted, 0o700)
        for name in LAYOUT:
            created = False
            try:
                os.mkdir(name, 0o700, dir_fd=mounted)
                created = True
            except FileExistsError:
                pass
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=mounted)
            try:
                info = os.fstat(fd)
                if info.st_uid not in (0, manifest["uid"]) or info.st_dev != os.fstat(mounted).st_dev:
                    raise VolumeRefused("VOLUME_LAYOUT_OWNER_CHANGED")
                if created:
                    os.fchown(fd, manifest["uid"], manifest["gid"])
                    os.fchmod(fd, 0o700)
                elif info.st_uid != manifest["uid"]:
                    raise VolumeRefused("VOLUME_LAYOUT_OWNER_CHANGED")
            finally:
                os.close(fd)
        os.fsync(mounted)
        state = os.open("state", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=mounted)
        try:
            for kind in ("imports", "exports"):
                name = "document-" + kind
                try:
                    os.mkdir(name, 0o700, dir_fd=state)
                    created = True
                except FileExistsError:
                    created = False
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
                try:
                    leaf = os.fstat(fd)
                    if leaf.st_dev != os.fstat(state).st_dev or leaf.st_uid not in (0, manifest["uid"]):
                        raise VolumeRefused("DOCUMENT_DATA_OWNER_CHANGED")
                    if created:
                        os.fchown(fd, manifest["uid"], manifest["gid"]); os.fchmod(fd, 0o700)
                    elif leaf.st_uid != manifest["uid"]:
                        raise VolumeRefused("DOCUMENT_DATA_OWNER_CHANGED")
                finally:
                    os.close(fd)
            os.fsync(state)
        finally:
            os.close(state)
    finally:
        os.close(mounted)
    root = os.path.join(os.readlink(f"/proc/self/fd/{directory}"), "root")
    if workspace:
        _, shared_fds, owner_fd = workspace
        if select.select([owner_fd], [], [], 0)[0]:
            raise VolumeRefused("SHARED_WORKSPACE_OWNER_EXITED")
        # A legacy bind of a proc FD from another mount namespace returns
        # EINVAL. Clone this exact subtree as a detached mount, then attach it
        # only in our private namespace; it retains the same ext4 superblock.
        for kind, shared_fd in shared_fds.items():
            target = root + ("/work" if kind == "work" else "/state/document-" + kind)
            if os.listdir(target):
                raise VolumeRefused("SHARED_WORKSPACE_TARGET_NOT_EMPTY")
            if LIBC.syscall(429, shared_fd, ctypes.c_char_p(b""), -100, ctypes.c_char_p(os.fsencode(target)), 0x04) != 0:
                refuse_os("SHARED_WORKSPACE_ATTACH")
            mount_call(None, target, None, 4096 | 32 | 2 | 4 | (1 if kind == "imports" else 0), None)
            os.close(shared_fd)
        # The borrowed mount pins the original filesystem. Its guardian pidfd
        # remains guardian-only for the entire domain lifetime.
        os.set_inheritable(owner_fd, True)
    try:
        mount_readonly_images(root, sealed, manifest["uid"], manifest["gid"])
    finally:
        for _, fd in sealed:
            os.close(fd)
    os.close(directory)
    namespace = os.readlink("/proc/self/ns/mnt")
    if namespace == prior_namespace:
        raise VolumeRefused("PRIVATE_NAMESPACE_NOT_CREATED")
    # Only the protected guardian receives this lock. It must retain it; an
    # executor must never receive arbitrary helper FDs or host volume paths.
    os.set_inheritable(lock, True)
    env = {**CLEAN_ENV, "HOME": root + "/home", "TMPDIR": root + "/tmp",
           "CWK_PROFILE_VOLUME_ROOT": root, "CWK_PROFILE_VOLUME_LOCK_FD": str(lock),
           "CWK_PROFILE_VOLUME_ID": manifest["volume_id"], "CWK_PROFILE_VOLUME_CAPACITY_BYTES": str(manifest["capacity_bytes"]),
           "CWK_PROFILE_VOLUME_LOOP": device, "CWK_PROFILE_VOLUME_NAMESPACE": namespace,
           "CWK_PROFILE_VOLUME_HELPER_PID": str(os.getpid())}
    if sealed:
        env["CWK_PROFILE_READONLY_IMAGES"] = json.dumps([value for value, _ in sealed], sort_keys=True, separators=(",", ":"))
    if workspace:
        env["CWK_PROFILE_SHARED_WORKSPACE"] = json.dumps(shared, sort_keys=True, separators=(",", ":"))
        env["CWK_PROFILE_SHARED_OWNER_FD"] = str(workspace[2])
    os.setgroups([])
    os.setgid(manifest["gid"])
    os.setuid(manifest["uid"])
    os.execve(argv[0], argv, env)


def copy_snapshot_fd(work, destination, helper_digest, max_bytes, max_files, exclude):
    """Load only the fixed digest-pinned copier; drop root before reading work."""
    if not isinstance(helper_digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", helper_digest):
        raise VolumeRefused("SNAPSHOT_HELPER_DIGEST")
    helper = Path(__file__).with_name("workspace.py")
    fd = os.open(helper, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_mode & 0o022 or before.st_size > 1 << 20:
            raise VolumeRefused("SNAPSHOT_HELPER_UNPROTECTED")
        data = os.read(fd, (1 << 20) + 1)
        after = os.fstat(fd)
        if len(data) != before.st_size or os.read(fd, 1) or (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns) or "sha256:" + hashlib.sha256(data).hexdigest() != helper_digest:
            raise VolumeRefused("SNAPSHOT_HELPER_CHANGED")
    finally:
        os.close(fd)
    target = Path(destination)
    if not target.is_absolute() or target.parent.resolve(strict=True) != target.parent or target.exists() or target.is_symlink():
        raise VolumeRefused("SNAPSHOT_DESTINATION")
    parent = os.stat(target.parent, follow_symlinks=False)
    workspace = os.fstat(work)
    if not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o077 or parent.st_uid != workspace.st_uid or parent.st_uid == 0:
        raise VolumeRefused("SNAPSHOT_DESTINATION_OWNER")
    os.setgroups([])
    os.setgid(parent.st_gid)
    os.setuid(parent.st_uid)
    module = {"__name__": "protected_workspace_copy", "__file__": str(helper)}
    exec(compile(data, str(helper), "exec"), module)
    started = time.time_ns()
    snapshot = module["snapshot"]("/work", target, max_bytes=max_bytes, max_files=max_files, exclude=exclude, source_fd=work)
    return snapshot, str(started), str(time.time_ns())


def snapshot_settled_workspace(path, descriptor, destination, helper_digest, max_bytes, max_files, exclude):
    """After exact guardian drain, pin the sole original image under its lock.
    Mount clean ext4 read-only/noload in a private namespace; never repair it."""
    root_only()
    if not isinstance(descriptor, dict) or set(descriptor) != {"schema_version", "volume_root", "volume_ref", "capacity_bytes"} or descriptor["schema_version"] != 1 or descriptor["volume_root"] != path:
        raise VolumeRefused("SETTLED_SNAPSHOT_OWNER_REQUIRED")
    directory = root_path(path)
    manifest, image = inspect(directory)
    lock = None
    point = None
    work = None
    try:
        if manifest["volume_id"] != descriptor["volume_ref"] or manifest["capacity_bytes"] != descriptor["capacity_bytes"]:
            raise VolumeRefused("SETTLED_SNAPSHOT_VOLUME_CHANGED")
        lock = lock_volume(directory)
        assert_no_loop(image)
        # ext4 superblock: kernel.org/doc/html/latest/filesystems/ext4/super.html
        # A readonly mount can replay the journal. Refuse recovery and use
        # ro,noload so this observer cannot change the accepted source image.
        superblock = os.pread(image, 1024, 1024)
        if len(superblock) != 1024 or struct.unpack_from("<H", superblock, 0x38)[0] != 0xEF53 or struct.unpack_from("<H", superblock, 0x3A)[0] != 1 or struct.unpack_from("<I", superblock, 0x60)[0] & 4:
            raise VolumeRefused("SETTLED_SNAPSHOT_FILESYSTEM_NOT_CLEAN")
        result = {**descriptor, "image_device": str(manifest["image_device"]), "image_inode": str(manifest["image_inode"]), "filesystem_uuid": str(uuid.UUID(bytes=superblock[0x68:0x78]))}
        if result["filesystem_uuid"] != manifest["volume_id"]:
            raise VolumeRefused("SETTLED_SNAPSHOT_FILESYSTEM_IDENTITY_CHANGED")
        point = os.open("root", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        protected(os.fstat(point), directory=True)
        if os.listdir(point):
            raise VolumeRefused("UNMOUNTED_VOLUME_TARGET_NOT_EMPTY")
        identities = [(os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in (directory, point)]
        if LIBC.unshare(0x00020000) != 0:
            refuse_os("PRIVATE_MOUNT_NAMESPACE_REFUSED")
        mount_call(None, "/", None, 16384 | (1 << 18), None)
        os.close(point)
        point = None
        os.close(directory)
        directory = root_path(path)
        point = os.open("root", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        if [(os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in (directory, point)] != identities:
            raise VolumeRefused("VOLUME_ROOT_CHANGED_DURING_NAMESPACE_SETUP")
        device, loop = new_loop(image, readonly=True)
        try:
            mount_call(device, f"/proc/self/fd/{point}", "ext4", 1 | 2 | 4, "noload,errors=remount-ro")
        finally:
            os.close(loop)
        mounted = os.open("root", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        try:
            work = os.open("work", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=mounted)
            if os.fstat(work).st_dev != os.fstat(mounted).st_dev or os.fstat(work).st_uid != manifest["uid"] or not os.fstatvfs(work).f_flag & os.ST_RDONLY:
                raise VolumeRefused("SETTLED_SNAPSHOT_WORK_CHANGED")
        finally:
            os.close(mounted)
        snapshot, started, finished = copy_snapshot_fd(work, destination, helper_digest, max_bytes, max_files, exclude)
        return {"schema_version": 1, "status": "captured_settled", "owner": result, "snapshot": snapshot, "started_at_ns": started, "finished_at_ns": finished}
    finally:
        for fd in (work, point, lock, image, directory):
            if fd is not None:
                os.close(fd)


def snapshot_workspace(path, descriptor, destination, helper_digest, max_bytes, max_files, exclude):
    """Capture the original live volume via its pinned work FD, never a path
    named by a worker. Bytes are copied after dropping root credentials."""
    root_only()
    if not isinstance(descriptor, dict) or descriptor.get("volume_root") != path:
        raise VolumeRefused("SNAPSHOT_OWNER_REQUIRED")
    result, work, owner = pin_workspace(path, descriptor.get("guardian_pid"), descriptor.get("boot_id"), descriptor.get("start_ticks"), descriptor)
    try:
        snapshot, started, finished = copy_snapshot_fd(work["work"], destination, helper_digest, max_bytes, max_files, exclude)
        if select.select([owner], [], [], 0)[0]:
            raise VolumeRefused("SNAPSHOT_OWNER_EXITED")
        current = Path(f"/proc/{result['guardian_pid']}/stat").read_text().rsplit(")", 1)[1].split()
        if current[19] != result["start_ticks"] or current[0] == "Z" or os.readlink(f"/proc/{result['guardian_pid']}/ns/mnt") != result["mount_namespace"]:
            raise VolumeRefused("SNAPSHOT_OWNER_CHANGED")
        return {"schema_version": 1, "status": "captured", "owner": result, "snapshot": snapshot,
                "started_at_ns": started, "finished_at_ns": finished}
    finally:
        for fd in work.values(): os.close(fd)
        os.close(owner)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    add = sub.add_parser("create")
    add.add_argument("path")
    add.add_argument("--capacity-bytes", type=int, required=True)
    add.add_argument("--uid", type=int, required=True)
    add.add_argument("--gid", type=int, required=True)
    launch = sub.add_parser("run")
    launch.add_argument("--readonly-images")
    launch.add_argument("--shared-workspace")
    launch.add_argument("path")
    launch.add_argument("argv", nargs=argparse.REMAINDER)
    observe = sub.add_parser("inspect")
    observe.add_argument("path")
    settled = sub.add_parser("settled")
    settled.add_argument("path")
    release = sub.add_parser("reclaim")
    release.add_argument("path")
    release.add_argument("--volume-id", required=True)
    share = sub.add_parser("workspace")
    share.add_argument("path")
    share.add_argument("--pid", type=int, required=True)
    share.add_argument("--boot-id", required=True)
    share.add_argument("--start-ticks", required=True)
    for name in ("snapshot-workspace", "snapshot-settled-workspace"):
        capture = sub.add_parser(name)
        capture.add_argument("path")
        capture.add_argument("--workspace-helper-digest", required=True)
        capture.add_argument("--deadline-ms", type=int, default=300000)
    args = parser.parse_args()
    if args.operation == "create":
        print(json.dumps(create(args.path, args.capacity_bytes, args.uid, args.gid), sort_keys=True))
    elif args.operation in ("snapshot-workspace", "snapshot-settled-workspace"):
        if not 1 <= args.deadline_ms <= 300000:
            raise VolumeRefused("SNAPSHOT_DEADLINE")
        signal.setitimer(signal.ITIMER_REAL, args.deadline_ms / 1000)
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise VolumeRefused("SNAPSHOT_REQUEST_LIMIT")
        request = json.loads(raw)
        if not isinstance(request, dict) or set(request) != {"owner", "destination", "max_bytes", "max_files", "exclude"}:
            raise VolumeRefused("SNAPSHOT_REQUEST")
        method = snapshot_workspace if args.operation == "snapshot-workspace" else snapshot_settled_workspace
        result = method(args.path, request["owner"], request["destination"], args.workspace_helper_digest, request["max_bytes"], request["max_files"], request["exclude"])
        print(json.dumps(result, sort_keys=True))
    elif args.operation == "reclaim":
        print(json.dumps(reclaim(args.path, args.volume_id), sort_keys=True))
    elif args.operation == "workspace":
        root_only()
        result, work, owner = pin_workspace(args.path, args.pid, args.boot_id, args.start_ticks)
        for fd in work.values(): os.close(fd)
        os.close(owner)
        print(json.dumps(result, sort_keys=True))
    elif args.operation in ("inspect", "settled"):
        root_only()
        directory = root_path(args.path)
        try:
            if args.operation == "settled":
                # A reclaimed volume has no image left to hold: it is settled, never runnable again.
                protected(os.fstat(directory), directory=True)
                record = read_reclaimed(directory)
                if record is not None and not os.path.lexists(f"/proc/self/fd/{directory}/image.ext4"):
                    print(json.dumps({**record, "status": "reclaimed"}, sort_keys=True))
                    return
            manifest, image = inspect(directory)
            lock = None
            try:
                if args.operation == "settled":
                    lock = lock_volume(directory)
                    assert_no_loop(image)
                print(json.dumps(manifest, sort_keys=True))
            finally:
                if lock is not None:
                    os.close(lock)
                os.close(image)
        finally:
            os.close(directory)
    else:
        if args.readonly_images is not None and len(args.readonly_images) > 65536:
            raise VolumeRefused("READONLY_IMAGE_MANIFEST_LIMIT")
        if args.shared_workspace is not None and len(args.shared_workspace) > 16384:
            raise VolumeRefused("SHARED_WORKSPACE_MANIFEST_LIMIT")
        run(args.path, args.argv[1:] if args.argv[:1] == ["--"] else args.argv, None if args.readonly_images is None else json.loads(args.readonly_images),
            None if args.shared_workspace is None else json.loads(args.shared_workspace))


if __name__ == "__main__":
    try:
        main()
    except (VolumeRefused, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(json.dumps({"status": "refused", "reason": str(error)}), file=sys.stderr)
        raise SystemExit(77)
