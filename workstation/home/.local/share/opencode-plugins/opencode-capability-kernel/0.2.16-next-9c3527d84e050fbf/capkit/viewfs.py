#!/usr/bin/env python3
"""THE VIEW A SANDBOX HAS OF A SHARED FOLDER (2026-12-15, review 43b finding 1 = review 42b finding 2).

A folder a sandbox sees or writes that agents (or the person) also write can gain a new child at any time: a repository cloned or moved into
project/vendor/other. A bind mount of that folder shows every new child at once, to every mount namespace: no mount option makes it stop
(propagation concerns mounts, not the folders inside one; a rename is no mount). Until 0.2.14 the kernel watched those folders (inotify) and
stopped the sandbox when a repository came: the sandbox could open it before the watcher acted, and a build looked only after it ended.

Here membership is decided where the sandbox looks, before it can see anything: a folder that may gain a child is never bound into a sandbox
as it is. It is served by this filesystem (FUSE, mounted with the setuid fusermount3, served by the kernel's own process), and the sandbox
binds the served folder. Every name the sandbox looks up is answered by `View.lookup`, synchronously, in the kernel's process:

- a folder below that is a separate project (boundary.PROJECT_MARKS, by a stat of its marks' names; nothing in it opened) is an EMPTY
  READ-ONLY folder, unless it is one of `own` (a top, a folder it writes, a place it names by its own name, which the person was asked about)
  or the draft (`keep`), whenever it came: before the start, a moment ago, or while the sandbox looks;
- the way to a place it names by its own name, inside such a project, is made of empty folders that lead only there;
- a folder that BECAME a separate project (git init) shows nothing more from then on: no lookup below it, no listing of it;
- nothing is created, renamed, linked or removed inside such a folder, and no such folder is moved or removed itself.

There is nothing to watch and nothing to stop: a repository that comes is an empty folder the moment it is there, for a running server and a
build alike; the server goes on serving, nobody is asked, nothing restarts. Ordinary work (files and folders that are no separate project)
is there as it is, for reading and, where the folder is written (bound writable), for writing, through the same names.

Every operation is done from a descriptor of a folder that was itself found this way (O_PATH, no link followed): a name the sandbox gives is
never resolved as a path by this process (it has the person's rights, outside the sandbox).

Since 0.2.15 (review 44b, findings 1, 2, 4 and 8):
- WHAT IS BOUND IS HELD, NOT NAMED (`pin`, `viewed`). Every place the command binds that is not the system's is held by a descriptor the moment
  the view is made, found component by component from / with no link followed anywhere on the way; from then on only that descriptor is used:
  the view serves it (a folder that may gain a child, and what is bound inside one), or bwrap binds the descriptor itself (--bind-fd: the
  kernel's own folders, single files). A place that became a link since it was approved by its name (a link to another project put there) is
  no place that was approved: nothing is started. A named place inside a separate project is found the same way (`open_named`).
- MEMBERSHIP IS ASKED OF EVERY HANDLE, WHENEVER IT IS ACQUIRED OR USED (`admit`): not only of the folder a name is looked up in, but of the
  whole way from the place it is shown by its own name down to it, after the descriptor was acquired (a mark that comes before the
  acquisition is seen) and at every read, write, listing, attribute and sync of a handle kept from before. What its kernel keeps in memory
  of a file in a folder that became a repository is dropped (`stale`: the pages of a mapping too), so a mapping reads it again, here.
- A SYNC IS A SYNC (FSYNCDIR, FSYNC): of the folder's or the file's own descriptor on the disk, and a failure is the sandbox's failure.
- Where the view is held by the sandbox's own namespaces (`enter`), the descriptors pass through what runs in front of bwrap (edge.py:
  --carry), and every one is closed before the capability runs.

Since review 45b (findings 2 and 3), ONE MUTATION AUTHORITY: nothing is changed and then refused, nothing is undone.
- Every change the sandbox asks for (write, truncate, open with O_TRUNC, create, mkdir, mknod, symlink, link, unlink, rmdir, rename, exchange,
  setattr, fallocate) is AUTHORIZED FIRST (admit: the handle, or the folder it changes, with the whole way to it; what is moved, removed or
  replaced is no separate project; no name that would make a folder a separate project, PROJECT_MARKS, is made, moved or removed in a folder
  that is not the sandbox's own) and only then MADE, by one call on what was admitted: the descriptor held (pwrite, ftruncate, the inode's own
  /proc/self/fd name) or one entry of the folder held (openat, mkdirat, unlinkat, renameat2 from its descriptor), never by walking a path
  again. A destructive flag is applied after the acquisition it belongs to: OPEN takes the file without O_TRUNC, admits it, then cuts that
  descriptor. Refused: nothing happened. Admitted: it happens whole. Until review 45b OPEN truncated before it refused, and a rename that a
  check after it rejected was "undone" by renaming back, which lost the destination it had replaced.
- Every operation of the view runs under one lock (`lock`): writes too (only the bytes of a READ are read outside it, and handed over only
  after an admission under it). No two operations of the view interleave: one that makes a folder a separate project through the view
  (refused where it is not the sandbox's own folder) and one that would change something below it are in one order.
- A folder made a separate project by a program OUTSIDE the view (the person's `git init`) can come between an authorization and its call.
  The order is then: the change is ordered BEFORE that establishment, and what is on the disk afterwards is what that serial order gives.
  Because: what establishes a boundary is a mark entry made in one folder (D/.git); the view's call changes only the object it holds (a file's
  bytes or size, an inode's mode or times) or one entry, not a mark, of a folder it holds; two changes of different objects, or of different
  entries of one folder, commute; so "change, then mark" and "mark, then change" leave the same disk. Where the mark makes the call itself
  impossible (a folder replaced or removed that is no longer empty) the call fails and changes nothing: the serial order "mark, then the
  change, refused". No call re-walks a name to an object after it was authorized: what is changed is what was admitted, or an entry of the
  folder admitted. Every later use is admitted again and refused (`admit`). What this does not order: a reader outside the view that reads
  the file in that instant (`git add` right after `git init`, both inside those microseconds) can read it as it was before the change; and a
  folder moved there by another program in that instant, under the very name being moved, is the one moved (Linux renames by name only).

Since review 46b (findings 2 and 3), THE ADMISSION TABLE: what is admitted before a change is not each handler's to remember. CHANGES says, for
every kind of change, what must be admitted (the object changed, as what it is: a folder held that became a separate project is not changed
itself; the folder an entry is made in, removed from or moved between; what is removed or replaced; what a link is made of; that an entry is
made new and never taken). View.change admits exactly that and then makes the change (View.make), and it is the only way to make one: no
handler calls anything that changes the disk (audited by the tests). A file that is there when CREATE runs is not made but TAKEN (View.take:
opened with nothing that changes it, admitted as OPEN admits) and only then cut. Until review 46b CREATE cut a file it had found there without
admitting it, and SETATTR changed the mode and times of a folder held without asking whether it had become a separate project.

Where the host cannot mount it, for whatever reason, the view is mounted in a user and mount namespace of the sandbox's own (`enter`, run
before bwrap) and served the same way. fusermount3 is a setuid-root program, and it can do nothing where root is no one: inside a user
namespace (the person's own uid mapped, root not: the scratch tree of an end-to-end run, a server started in one), or with no_new_privs (inside
another sandbox). Only where that namespace cannot be made either is nothing started.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import queue
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from capkit.boundary import PROJECT_MARKS, within  # noqa: E402

FUSERMOUNT = "/usr/bin/fusermount3"
PYTHON = "/usr/bin/python3"
CLONE_NEWNS, CLONE_NEWUSER = 0x00020000, 0x10000000
MS_NOSUID, MS_NODEV, MS_REC, MS_SLAVE = 2, 4, 1 << 14, 1 << 19
PATH_FD = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
DIR_FD = PATH_FD | os.O_DIRECTORY  # a folder on the way: a link there (O_NOFOLLOW) is no folder (ENOTDIR)
NOTIFY_INVAL_INODE = 2  # fuse_notify_code: what the sandbox's kernel keeps of a file (its pages, a mapping's too) is dropped
MAX_WRITE = 128 << 10
BUF = MAX_WRITE + (64 << 10)
WORKERS = 4
# Nothing is kept by the sandbox's kernel: every walk asks again. A folder: a folder that became a repository shows nothing more at once. A file
# and attributes: a file an agent wrote or replaced a moment ago is read as it is now (a name kept would lead to the file it replaced).
DIR_S = CACHE_S = 0

# opcodes (linux/fuse.h)
LOOKUP, FORGET, GETATTR, SETATTR, READLINK, SYMLINK, MKNOD, MKDIR, UNLINK, RMDIR, RENAME, LINK, OPEN, READ, WRITE, STATFS, RELEASE = \
    1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18
FSYNC, FLUSH, INIT, OPENDIR, READDIR, RELEASEDIR, FSYNCDIR, CREATE, INTERRUPT, DESTROY, BATCH_FORGET, FALLOCATE, RENAME2 = \
    20, 25, 26, 27, 28, 29, 30, 35, 36, 38, 42, 43, 45
NO_REPLY = (FORGET, BATCH_FORGET, INTERRUPT)
# INIT flags
ASYNC_READ, ATOMIC_O_TRUNC, BIG_WRITES, AUTO_INVAL_DATA, PARALLEL_DIROPS, MAX_PAGES = 1, 8, 32, 1 << 12, 1 << 18, 1 << 22
# SETATTR valid bits
F_MODE, F_UID, F_GID, F_SIZE, F_ATIME, F_MTIME, F_FH, F_ATIME_NOW, F_MTIME_NOW = 1, 2, 4, 8, 16, 32, 64, 128, 256
RENAME_NOREPLACE, RENAME_EXCHANGE = 1, 2

IN_HDR = struct.Struct("<IIQQIIIHH")      # len opcode unique nodeid uid gid pid total_extlen padding
OUT_HDR = struct.Struct("<IiQ")           # len error unique
ATTR = struct.Struct("<QQQQQQIIIIIIIIII")  # ino size blocks atime mtime ctime (nsec x3) mode nlink uid gid rdev blksize flags
ENTRY = struct.Struct("<QQQQII")          # nodeid generation entry_valid attr_valid (nsec x2)
ATTR_OUT = struct.Struct("<QII")          # attr_valid attr_valid_nsec dummy
OPEN_OUT = struct.Struct("<QII")
INIT_OUT = struct.Struct("<IIIIHHIIHHII6I")
RW_IN = struct.Struct("<QQIIQII")         # fh offset size flags lock_owner flags padding
SETATTR_IN = struct.Struct("<IIQQQQQQIIIIIIII")
DIRENT = struct.Struct("<QQII")
STATFS_OUT = struct.Struct("<QQQQQIIII6I")

_libc = ctypes.CDLL(None, use_errno=True)

# THE ADMISSION TABLE (review 46b, findings 2 and 3): every kind of change the view makes, and what is admitted before it is made. View.change is
# the ONE place in the view that changes the disk: it admits what this says, and then makes the change by one call on what it admitted. No
# handler changes anything itself (the test audits this module for it), so no handler can leave out a check: until review 46b each handler
# admitted what it thought of, and CREATE cut a file it had found there without admitting it (finding 2), SETATTR changed a folder it had not
# asked was a separate project itself (finding 3).
#   object  what is changed (a file's bytes, size or allocation; an inode's mode or times), held by its descriptor: in a folder written, admitted
#           with the whole way to it AND as what it is (inside: a folder that is a separate project is not changed itself; its own folders, the
#           tops and the places named, are the sandbox's)
#   folder  the folder an entry is made in, removed from, or moved from or to: a real folder, written, admitted with what is in it (target); the
#           entry's name plain, and no mark of a separate project where the folder is not the sandbox's own
#   new     the entry is made new: never one that is there taken instead (O_CREAT|O_EXCL; mkdirat, mknodat, symlinkat, linkat fail with EEXIST)
#   entry   what is there under the name, removed, replaced or exchanged with, is no separate project
#   source  what a hard link is made of, admitted as an object
CHANGES = {
    "write": ("object",),             # WRITE
    "size": ("object",),              # SETATTR size; OPEN with O_TRUNC, and CREATE with O_TRUNC of a file that was there: after it was taken (View.take)
    "allocate": ("object",),          # FALLOCATE
    "mode": ("object",),              # SETATTR mode (fchmod of a folder held too)
    "times": ("object",),             # SETATTR atime, mtime (futimens of a folder held too)
    "create": ("folder", "new"),      # CREATE: the file made; one that is there is taken (View.take), never made
    "mkdir": ("folder", "new"),       # MKDIR
    "mknod": ("folder", "new"),       # MKNOD
    "symlink": ("folder", "new"),     # SYMLINK
    "link": ("folder", "new", "source"),  # LINK
    "unlink": ("folder", "entry"),    # UNLINK
    "rmdir": ("folder", "entry"),     # RMDIR
    "rename": ("folder", "entry"),    # RENAME, RENAME2 (both ends: each folder, each entry; the one replaced or exchanged with included)
}


class Refused(Exception):
    """No view could be made (a folder that cannot be opened): nothing is started (it would see the folders as they are)."""


def marked_at(fd: int) -> bool:
    """A mark of a separate project in the folder `fd` (its name, not followed; nothing in it opened)."""
    for m in PROJECT_MARKS:
        if os.access(m, os.F_OK, dir_fd=fd, follow_symlinks=False):
            return True
    return False


def plain(name: str) -> bool:
    return bool(name) and name not in (".", "..") and "/" not in name and "\0" not in name


def pin(path: str, at: int | None = None, rel: str | None = None, last_link: bool = False) -> int:
    """THE way a place is held by its name: component by component, from / (or from the folder `at`, the names of `rel`), no link followed
    anywhere on the way (O_PATH, O_NOFOLLOW): a descriptor of what is there now. OSError ELOOP or ENOTDIR where a part of the way is a link: a
    place that was approved by its name and has become a link since (to another project, say) is not what was approved, and it is not held,
    never followed to where the link leads. `last_link`: the place itself may be a link (held as the link, never followed)."""
    names = [x for x in (rel if rel is not None else path).split("/") if x]
    if at is None and not os.path.isabs(path) or any(x in (".", "..") for x in names):
        raise OSError(errno.EINVAL, f"{path} is no plain path")
    fd, mine = (os.open("/", DIR_FD), True) if at is None else (at, False)
    try:
        for i, name in enumerate(names):
            last = i == len(names) - 1
            nxt = os.open(name, PATH_FD if last else DIR_FD, dir_fd=fd)
            if mine:
                os.close(fd)
            fd, mine = nxt, True
            if last and not last_link and stat.S_ISLNK(os.fstat(fd).st_mode):
                raise OSError(errno.ELOOP, f"{path} is a link")
        return fd if mine else os.dup(fd)
    except BaseException:
        if mine:
            os.close(fd)
        raise


def make_dirs(path: str, mode: int = 0o777) -> None:
    """A folder made where it is named (and the folders on its way), every part found as pin finds it, from / with no link followed: a link on
    the way is refused (OSError ENOTDIR or ELOOP), never followed to make a folder where it leads (review 45b, finding 1: a granted folder is
    made by its granted name, as it is held)."""
    names = [x for x in path.split("/") if x]
    if not os.path.isabs(path) or any(x in (".", "..") for x in names):
        raise OSError(errno.EINVAL, f"{path} is no plain path")
    fd = os.open("/", DIR_FD)
    try:
        for name in names:
            try:
                nxt = os.open(name, DIR_FD, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(name, mode, dir_fd=fd)
                except FileExistsError:
                    pass
                nxt = os.open(name, DIR_FD, dir_fd=fd)
            os.close(fd)
            fd = nxt
    finally:
        os.close(fd)


class Node:
    __slots__ = ("id", "fd", "path", "kind", "n", "own", "syn", "top", "key")

    def __init__(self, id_, fd, path, kind, own=False, syn=None, top=False, key=None):
        self.id, self.fd, self.path, self.kind, self.n, self.own, self.syn, self.top, self.key = id_, fd, path, kind, 0, own, syn, top, key


class Handle:
    """What the sandbox opened: a file (`fd`, the file itself, opened as asked), a folder (`fd`, the folder itself, for its sync), or an empty
    one laid there (syn). `node`: what it is of the view, asked again at every use (admit)."""
    __slots__ = ("kind", "node", "fd", "ents")

    def __init__(self, kind, node, fd=-1):
        self.kind, self.node, self.fd, self.ents = kind, node, fd, None


class View:
    """`tops` (folders) served below one mount: `at(top)` is where the sandbox binds it from. `own`: folders whose own marks change nothing
    (it sees or writes them by their own names); `named`: places inside separate projects it names by their own names (shown as they are,
    reached through empty folders); `ways`: other places inside the served folders that the sandbox's command lays something over
    ({path: "dir" | "file"}: shown as an empty folder or file, so that what is laid there has a place, and nothing of what is there is
    shown); `keep`: a build's draft, no other project, not looked into; `writable`: tops that may be written. `pins`: {path: descriptor} of the
    tops and of what the command binds inside them, held since the command was read (viewed: pin), the view's from now on; a top not among
    them is pinned at the start. `carried`: descriptors bwrap binds itself (--bind-fd), held until the view is closed. With no tops nothing is
    mounted."""

    def __init__(self, base: str, tops, *, own=(), named=(), ways=None, keep=(), writable=(), pins=None, carried=()):
        self.base = base
        self.tops = [os.path.normpath(t) for t in tops]
        self.own = {os.path.normpath(x) for x in [*self.tops, *own, *named]}
        self.named = {os.path.normpath(x) for x in named}
        self.ways = {os.path.normpath(k): v for k, v in (ways or {}).items()}
        self.keep = tuple(os.path.normpath(x) for x in keep)
        self.writable = {os.path.normpath(x) for x in writable}
        self.pins = dict(pins or {})
        self.anchors: dict[str, int] = {}  # the places the sandbox is shown by their own names and binds, held: where every way is walked from
        self.carried = list(carried)
        self.lock = threading.Lock()
        self.nodes: dict[int, Node] = {}
        self.by_key: dict = {}
        self.handles: dict[int, Handle] = {}
        self.next_id, self.next_fh = 2, 1
        self.fd = -1
        self.sock = None
        self.helper = None
        self.mnt = None
        self.entered = False  # mounted by `enter` in the sandbox's own namespaces, not on the host
        self.theirs = None
        self.host_why = ""
        self.threads: list[threading.Thread] = []
        self.stale = queue.Queue()  # node ids whose kept pages the sandbox's kernel drops (notifier)
        self.pending, self.pending_lock = set(), threading.Lock()
        self.uid, self.gid, self.t0 = os.getuid(), os.getgid(), time.time()

    # --- mounting -------------------------------------------------------------------------------------------------------------------------
    def at(self, top: str) -> str:
        return os.path.join(self.mnt, str(self.tops.index(os.path.normpath(top))))

    def start(self) -> "View":
        if not self.tops:
            return self
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)  # one descriptor per name the sandbox's kernel keeps found (FORGET lets it go)
        if soft < hard:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
        root = Node(1, -1, "/", "dir", syn=True)
        self.nodes[1] = root
        for t in self.tops:
            try:
                fd = self.pins.pop(t, None)
                if fd is None:
                    fd = pin(t)  # held as it is now, no link on the way: like a bind of it
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    os.close(fd)
                    raise OSError(errno.ENOTDIR, "no folder")
            except OSError as e:
                self.close()
                raise Refused(f"{t} cannot be shown: {e.strerror or e}") from None
            self.anchors[t] = fd
        self.anchors.update(self.pins)  # what the command binds inside them
        self.pins = {}
        for t in self.tops:
            n = Node(self.next_id, os.dup(self.anchors[t]), t, "dir", own=True, top=True)
            n.n = 1 << 40
            self.nodes[n.id] = n
            self.next_id += 1
        settle(self.base)
        os.makedirs(self.base, mode=0o700, exist_ok=True)
        self.mnt = os.path.join(self.base, f"{os.getpid()}-{os.urandom(4).hex()}")
        os.mkdir(self.mnt, 0o700)
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            env = {"PATH": "/usr/bin:/bin", "_FUSE_COMMFD": str(theirs.fileno())}
            self.helper = subprocess.Popen([FUSERMOUNT, "-o", "rw,nosuid,nodev,default_permissions,auto_unmount,fsname=capkit-view,subtype=capkit", "--",
                                            self.mnt], env=env, pass_fds=(theirs.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.PIPE, close_fds=True)
            theirs.close()
            ours.settimeout(20)
            try:
                _, fds, _, _ = socket.recv_fds(ours, 1, 1)
            except (OSError, socket.timeout) as e:
                fds = []
                why = str(e)
            if not fds:
                err = b""
                try:
                    self.helper.wait(5)
                    err = self.helper.stderr.read() or b""
                except subprocess.TimeoutExpired:
                    pass
                # the host could not mount it (fusermount3 has no rights here: a user namespace, no_new_privs, ...): the sandbox's own
                # namespaces hold it (enter); only if they cannot either is nothing started
                ours.close()
                self.entered = True
                self.host_why = " ".join((err.decode(errors="replace").strip() or locals().get("why", "fusermount3 gave nothing")).split())[:300]
                self.sock, self.theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                threading.Thread(target=self.attach, daemon=True).start()
                return self
            self.fd = fds[0]
            os.set_inheritable(self.fd, False)
            self.sock = ours  # kept open: fusermount3 (auto_unmount) unmounts when it closes, also when this process ends
        except BaseException:
            ours.close()
            self.close()
            raise
        return self.serving()

    def serving(self) -> "View":
        for _ in range(WORKERS):
            t = threading.Thread(target=self.serve, daemon=True)
            t.start()
            self.threads.append(t)
        threading.Thread(target=self.notifier, daemon=True).start()
        return self

    def close(self) -> None:
        if self.mnt and os.path.isdir(self.mnt):
            subprocess.run([FUSERMOUNT, "-u", "-z", "--", self.mnt], env={"PATH": "/usr/bin:/bin"}, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        if self.sock is not None:
            if self.entered:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)  # `attach`, if it still waits, ends
                except OSError:
                    pass
            self.sock.close()
            self.sock = None
        if self.theirs is not None:
            self.theirs.close()
            self.theirs = None
        self.stale.put(None)
        if self.fd >= 0:
            fd, self.fd = self.fd, -1
            os.close(fd)
        if self.helper is not None:
            try:
                self.helper.wait(10)
            except subprocess.TimeoutExpired:
                self.helper.kill()
                self.helper.wait(5)
            if self.helper.stderr:
                self.helper.stderr.close()
            self.helper = None
        with self.lock:
            for n in self.nodes.values():
                if n.fd >= 0:
                    os.close(n.fd)
                    n.fd = -1
            for h in self.handles.values():
                if h.fd >= 0:
                    os.close(h.fd)
                    h.fd = -1
            for fd in [*self.anchors.values(), *self.pins.values(), *self.carried]:
                os.close(fd)
            self.nodes.clear()
            self.handles.clear()
            self.anchors, self.pins, self.carried = {}, {}, []
        if self.mnt:
            try:
                os.rmdir(self.mnt)
            except OSError:
                pass

    def attach(self) -> None:
        """`enter` mounted the view: its descriptor, opened in the sandbox's namespace (FUSE takes no other there), served from here."""
        try:
            _, fds, _, _ = socket.recv_fds(self.sock, 1, 1)
        except OSError:
            return
        if fds:
            self.fd = fds[0]
            self.serving()

    def prefix(self) -> list[str]:
        """What runs bwrap: nothing (the view is on the host), or `enter`, which mounts it in namespaces of the sandbox's own first."""
        return [PYTHON, "-I", "-B", os.path.abspath(__file__), "--enter", self.mnt, str(self.theirs.fileno()), self.host_why, "--"] if self.entered else []

    def pass_fds(self) -> tuple:
        """Every descriptor what runs bwrap is given: the way `enter` hands the view back, and what bwrap binds itself (--bind-fd)."""
        return (*((self.theirs.fileno(),) if self.entered else ()), *self.carried)

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()

    # --- the boundary ---------------------------------------------------------------------------------------------------------------------
    def kept(self, path: str) -> bool:
        """In the draft, or on the way to it: no other project."""
        return any(within(path, [k]) or within(k, [path]) for k in self.keep)

    def apart(self, path: str, fd: int) -> bool:
        """A folder that is a project of its own, not one it sees by its own name: shown as an empty folder."""
        return path not in self.own and not self.kept(path) and marked_at(fd)

    def toward(self, path: str) -> list[str]:
        """The names below `path` on the way to the places named, or laid over, inside a separate project."""
        out = set()
        for p in [*self.named, *self.ways]:
            if p != path and within(p, [path]):
                out.add(p[len(path.rstrip("/")) + 1:].split("/", 1)[0])
        return sorted(out)

    def way(self, path: str) -> bool:
        """On the way to a place the command binds (held: anchors): a folder, or nothing (bwrap never follows a link here to find it)."""
        return any(a != path and within(a, [path]) for a in list(self.anchors))

    def start_of(self, path: str) -> tuple[str, int, bool]:
        """Where the way to `path` is walked from: the nearest place above it (or it) shown by its own name: one held (a top, what the command
        binds), or a named place, found now from the one held above it, no link on the way (open_named's authority). (path, descriptor, whether
        the caller closes it)."""
        anchors = self.anchors
        best = None
        for a in (*anchors, *self.named):
            if (path == a or path.startswith(a + "/")) and (best is None or len(a) > len(best)):
                best = a
        if best is None:
            raise OSError(errno.ENOENT, f"{path} is in no place it is shown")
        if best in anchors:
            return best, anchors[best], False
        held = max((a for a in anchors if within(best, [a])), key=len, default=None)
        if held is None:
            raise OSError(errno.ENOENT, f"{best} is in no place it is shown")
        return best, pin(best, at=anchors[held], rel=best[len(held):], last_link=True), True

    def admit(self, path: str, fd: int, inside: bool = False) -> None:
        """THE MEMBERSHIP, asked of every handle when it is acquired and whenever it is used (review 44b, finding 2): what `fd` holds, found at
        `path`, is at `path` now, and nothing on the way to it from the place the sandbox is shown by its own name (start_of) is a separate
        project (apart); `inside`: what is in it is asked for, so it is no separate project itself either. Walked by names, no link followed,
        AFTER the handle was acquired: a mark that came before the acquisition is seen here; one that comes after this came after the access.
        A file that lies in no folder any more (removed while open) lies in none of them. OSError (ENOENT, ESTALE) where it is not admitted;
        what the sandbox's kernel keeps of what lies below a folder found apart is dropped (stale)."""
        want = os.fstat(fd)
        gone = want.st_nlink == 0 and not stat.S_ISDIR(want.st_mode)
        start, sfd, close_start = self.start_of(path)
        names = [x for x in path[len(start):].split("/") if x]
        cur, mine, p, last = sfd, close_start, start, len(names) - 1
        own, keep = self.own, self.keep
        try:
            for i, name in enumerate(names):
                try:
                    nxt = os.open(name, PATH_FD if i == last else DIR_FD, dir_fd=cur)
                except (FileNotFoundError, NotADirectoryError):
                    if gone:
                        return
                    raise OSError(errno.ESTALE, f"{path} is no longer where it was found") from None
                if mine:
                    os.close(cur)
                cur, mine = nxt, True
                p = p + "/" + name
                if i != last and p not in own and (not keep or not self.kept(p)) and marked_at(cur):
                    self.dropped(p)
                    raise OSError(errno.ENOENT, f"{p} became a repository of its own")
            st = os.fstat(cur) if mine else os.fstat(sfd)
            if st.st_ino != want.st_ino or st.st_dev != want.st_dev:
                if gone:
                    return
                raise OSError(errno.ESTALE, f"{path} is no longer where it was found")
            if inside and stat.S_ISDIR(st.st_mode) and self.apart(path, cur):
                self.dropped(path)
                raise OSError(errno.ENOENT, f"{path} became a repository of its own")
        finally:
            if mine:
                os.close(cur)

    def dropped(self, path: str) -> None:
        """What the sandbox's kernel keeps of what lies in `path` (a folder found apart) is dropped: its pages, a mapping's too, read again here."""
        for n in list(self.nodes.values()):
            if not n.syn and not n.top and within(n.path, [path]):
                with self.pending_lock:
                    if n.id in self.pending:
                        continue
                    self.pending.add(n.id)
                self.stale.put(n.id)

    def notifier(self) -> None:
        while True:
            nid = self.stale.get()
            if nid is None or self.fd < 0:
                return
            with self.pending_lock:
                self.pending.discard(nid)
            try:  # never from a thread that answers a request: the kernel may wait for that answer while it drops the pages
                os.write(self.fd, OUT_HDR.pack(OUT_HDR.size + 24, NOTIFY_INVAL_INODE, 0) + struct.pack("<Qqq", nid, 0, 0))
            except OSError:
                pass

    def used(self, n: Node, inside: bool = False) -> None:
        """A node found before, used now: admitted again (a top is the place itself)."""
        if not n.syn and not n.top and n.fd >= 0:
            self.admit(n.path, n.fd, inside)

    # --- nodes ----------------------------------------------------------------------------------------------------------------------------
    def node(self, nid: int) -> Node:
        n = self.nodes.get(nid)
        if n is None:
            raise OSError(errno.ESTALE, "stale")
        return n

    def known(self, key, make) -> Node:
        """One node per inode (or per empty folder): what the sandbox looks up twice is the same to it."""
        n = self.by_key.get(key)
        if n is None:
            n = make(self.next_id)
            n.key = key
            self.next_id += 1
            self.nodes[n.id] = n
            self.by_key[key] = n
        return n

    def real(self, fd: int, path: str, own: bool) -> Node:
        st = os.fstat(fd)
        kind = "dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode) else "link" if stat.S_ISLNK(st.st_mode) else "other"
        key = ("ino", st.st_dev, st.st_ino)
        n = self.by_key.get(key)
        if n is not None and not n.syn:
            os.close(fd)
            n.path = path
            return n
        return self.known(key, lambda i: Node(i, fd, path, kind, own=own))

    def synthetic(self, path: str, kind: str = "dir") -> Node:
        return self.known(("syn", path, kind), lambda i: Node(i, -1, path, kind, syn=True))

    def open_named(self, path: str) -> Node:
        """A place the person was asked about by this name, inside a separate project: found from the place held above it (a top), component by
        component, no link followed on the way (pin), as every bound place is (review 44b, finding 1)."""
        if path in self.anchors:
            return self.real(os.dup(self.anchors[path]), path, True)
        held = max((a for a in self.anchors if within(path, [a])), key=len, default=None)
        if held is None:
            raise OSError(errno.ENOENT, path)
        return self.real(pin(path, at=self.anchors[held], rel=path[len(held):], last_link=True), path, True)

    def child(self, parent: Node, name: str) -> Node:
        """THE lookup: what the sandbox finds at `name` in `parent`, decided now: acquired first, then admitted (the whole way to it)."""
        if not plain(name):
            raise OSError(errno.ENOENT, name)
        if parent.id == 1:
            if not name.isdigit() or int(name) + 2 not in self.nodes or not self.nodes[int(name) + 2].top:
                raise OSError(errno.ENOENT, name)
            return self.nodes[int(name) + 2]
        path = os.path.join(parent.path, name)
        if parent.syn:  # inside a separate project: only the way to what is named, or laid over
            if path in self.named:
                try:
                    return self.open_named(path)
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except OSError as e:
                    if e.errno != errno.ELOOP:
                        raise
            if path in self.ways and self.ways[path] == "file":
                return self.synthetic(path, "file")
            if path in self.ways or self.toward(path):
                return self.synthetic(path)
            raise OSError(errno.ENOENT, name)
        if path in self.anchors:  # a place the command binds: what was held when the command was read (a bind of it)
            return self.real(os.dup(self.anchors[path]), path, True)
        if parent.fd < 0 or parent.kind != "dir":
            raise OSError(errno.ENOTDIR, name)
        fd = os.open(name, PATH_FD, dir_fd=parent.fd)
        try:
            st = os.fstat(fd)
            if self.way(path) and not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ENOENT, f"{path} is no folder on the way to what is bound")
            self.admit(path, fd)
            if stat.S_ISDIR(st.st_mode) and self.apart(path, fd):
                os.close(fd)
                self.dropped(path)  # what its kernel kept of what lies in it, when it was no repository yet, goes
                return self.synthetic(path)
        except BaseException:
            os.close(fd)
            raise
        return self.real(fd, path, path in self.own)

    def target(self, parent: Node, name: str) -> tuple[int, str]:
        """THE AUTHORIZATION of a change of one entry (`name`) of a folder (made, removed, moved from or to): the folder is a real one, written,
        admitted with what is in it (no separate project on the way to it, none itself), and `name` is plain and no mark of a separate project
        where the folder is not the sandbox's own (made there, it would make the folder one; removed or moved away, it would unmake one). Its
        descriptor, held, is what the change is made from (no path walked again)."""
        if parent.syn or parent.kind != "dir" or parent.fd < 0:
            raise OSError(errno.EACCES, name)
        if not plain(name):
            raise OSError(errno.EINVAL, name)
        self.used(parent, inside=True)
        if not self.writes(parent.path):
            raise OSError(errno.EROFS, name)
        if name in PROJECT_MARKS and parent.path not in self.own and not self.kept(parent.path):
            raise OSError(errno.EACCES, f"{os.path.join(parent.path, name)}: a separate project is not made, or unmade, here")
        return parent.fd, os.path.join(parent.path, name)

    def found(self, parent: Node, name: str, kind: str) -> Node:
        """What a change made at `name` of the folder held (`parent`, admitted by the change), as the sandbox is shown it: acquired, then admitted, as any lookup. The change
        was authorized and made; where what is there now is not admitted (a folder on the way became a separate project after the change, which
        is ordered before it), it is shown as an empty one of its kind (the kind made: the sandbox's kernel takes no other): nothing of what is
        there is shown, and nothing is refused that was made. What the sandbox asks of it next comes after the boundary, and is refused."""
        path = os.path.join(parent.path, name)
        fd = os.open(name, PATH_FD, dir_fd=parent.fd)
        try:
            self.admit(path, fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode) and self.apart(path, fd):
                raise OSError(errno.ENOENT, path)
        except OSError:
            os.close(fd)
            return self.synthetic(path, kind)
        return self.real(fd, path, False)

    # --- THE MUTATION AUTHORITY (CHANGES) ----------------------------------------------------------------------------------------------
    def change(self, kind: str, *, obj: tuple[str, int] | None = None, at: tuple[Node, str] | None = None, to: tuple[Node, str] | None = None,
               source: Node | None = None, **how):
        """THE one place the view changes the disk (review 46b, findings 2 and 3): what CHANGES says of `kind` is admitted, in that order, and
        only then is the change made, by one call on what was admitted: `obj` (path, descriptor) the object changed; `at` (folder, name) the
        entry made, removed or moved, and `to` where it is moved; `source` what a link is made of. Refused: nothing happened. (Called under
        the view's one lock: module docstring.)"""
        what = CHANGES[kind]
        if "object" in what:
            self.object(*obj)
        ends = [self.target(*e) for e in (at, to) if e is not None] if "folder" in what else []
        if "entry" in what:
            for (dfd, path), (_, name) in zip(ends, (at, to)):
                self.not_apart(dfd, name, path)
        if "source" in what:
            if source.syn or source.kind != "file" or source.fd < 0:
                raise OSError(errno.EPERM, source.path)
            self.admit(source.path, source.fd, inside=True)
        return self.make(kind, obj, [(dfd, name) for (dfd, _), (_, name) in zip(ends, (at, to))], source, how)

    def object(self, path: str, fd: int) -> None:
        """The "object" admission: what is changed lies where the sandbox writes, is where it was found with no separate project on the way to
        it, and is none itself (a folder: inside)."""
        if fd < 0:
            raise OSError(errno.EACCES, path)
        if not self.writes(path):
            raise OSError(errno.EROFS, path)
        self.admit(path, fd, inside=True)

    def make(self, kind: str, obj, ends, source, how):
        """The change itself, after change() admitted it: one call on what was admitted (a descriptor held, or one entry of a folder held)."""
        fd = obj[1] if obj else -1
        if kind == "write":
            return os.pwrite(fd, how["data"], how["offset"])
        if kind == "size":  # on that very inode; through a writable descriptor of it (its /proc/self/fd name, no path walked) where `fd` reads
            if fcntl.fcntl(fd, fcntl.F_GETFL) & (os.O_ACCMODE | os.O_PATH) not in (os.O_RDONLY, os.O_PATH):
                return os.ftruncate(fd, how["size"])
            w = os.open(f"/proc/self/fd/{fd}", os.O_WRONLY | os.O_CLOEXEC)
            try:
                return os.ftruncate(w, how["size"])
            finally:
                os.close(w)
        if kind == "allocate":
            return os.posix_fallocate(fd, how["offset"], how["length"])
        if kind == "mode":
            return os.chmod(f"/proc/self/fd/{fd}", how["mode"])
        if kind == "times":
            return os.utime(f"/proc/self/fd/{fd}", ns=how["ns"])
        (dfd, name), *rest = ends
        if kind == "create":  # O_EXCL: made new, or EEXIST (the caller takes the one there: take); O_NONBLOCK: never held up by a fifo
            fl = (how["flags"] | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK) & ~(os.O_NOCTTY | os.O_TRUNC | getattr(os, "O_DIRECT", 0))
            return os.open(name, fl, how["mode"], dir_fd=dfd)
        if kind == "mkdir":
            return os.mkdir(name, how["mode"], dir_fd=dfd)
        if kind == "mknod":
            return os.mknod(name, how["mode"], 0, dir_fd=dfd)
        if kind == "symlink":
            return os.symlink(how["link"], name, dir_fd=dfd)
        if kind == "link":  # the inode held (its /proc/self/fd name), into the folder held
            return os.link(self.magic(source), name, dst_dir_fd=dfd, follow_symlinks=True)
        if kind in ("unlink", "rmdir"):
            return (os.rmdir if kind == "rmdir" else os.unlink)(name, dir_fd=dfd)
        if kind == "rename":  # one call, from the two folders held; nothing checked after it, nothing undone (review 45b, finding 3)
            (ddfd, new), = rest
            if _libc.renameat2(dfd, name.encode("utf-8", "surrogateescape"), ddfd, new.encode("utf-8", "surrogateescape"), how["flags"]) != 0:
                raise OSError(ctypes.get_errno(), name)
            return None
        raise OSError(errno.ENOSYS, kind)

    def created(self, parent: Node, name: str, flags: int, mode: int) -> tuple[int, str]:
        """CREATE (review 46b, finding 2): a file MADE new in the folder (change "create": O_EXCL, so the making never acquires one that is
        there), or, where one is there and the sandbox did not ask for O_EXCL, that one TAKEN (take: nothing that changes it, admitted as OPEN
        admits what it opens) and only then cut where O_TRUNC was asked (change "size"). Until review 46b CREATE admitted the folder alone, opened
        the name with O_CREAT (which takes a file that is there), and cut that file unadmitted: one put there, in a folder that had become a
        separate project meanwhile, was emptied and handed to the sandbox. A file removed between the two is made again."""
        for _ in range(16):
            try:
                return self.change("create", at=(parent, name), flags=flags, mode=mode), os.path.join(parent.path, name)
            except FileExistsError:
                if flags & os.O_EXCL:
                    raise
            try:
                h, path = self.take(parent, name, flags)
            except FileNotFoundError:
                continue
            try:
                if flags & os.O_TRUNC:
                    self.change("size", obj=(path, h), size=0)
            except BaseException:
                os.close(h)
                raise
            return h, path
        raise OSError(errno.EAGAIN, name)

    def take(self, parent: Node, name: str, flags: int) -> tuple[int, str]:
        """A file that is there, TAKEN to be changed (CREATE where one is there and O_EXCL was not asked): from the folder authorized for the
        create (target), opened with nothing that changes it (no O_CREAT, no O_TRUNC), and admitted as OPEN admits what it opens: the whole
        way to it, as what it is, where the sandbox writes. Only then may it be cut (change "size")."""
        dfd, path = self.target(parent, name)
        fl = (flags & ~(os.O_CREAT | os.O_EXCL | os.O_NOCTTY | os.O_TRUNC | getattr(os, "O_DIRECT", 0))) | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        h = os.open(name, fl, dir_fd=dfd)
        try:
            if not stat.S_ISREG(os.fstat(h).st_mode):
                raise OSError(errno.EACCES, name)
            self.object(path, h)
        except BaseException:
            os.close(h)
            raise
        return h, path

    def writes(self, path: str) -> bool:
        return any(within(path, [w]) for w in self.writable)

    def not_apart(self, dfd: int, name: str, path: str) -> None:
        """What is moved or removed is no separate project (nor what is replaced)."""
        try:
            fd = os.open(name, PATH_FD, dir_fd=dfd)
        except FileNotFoundError:
            return
        try:
            if stat.S_ISDIR(os.fstat(fd).st_mode) and self.apart(path, fd):
                raise OSError(errno.EACCES, f"{path} is a repository of its own")
        finally:
            os.close(fd)

    # --- attributes -----------------------------------------------------------------------------------------------------------------------
    def attr(self, n: Node) -> bytes:
        if n.syn:
            t = int(self.t0)
            mode = {"dir": stat.S_IFDIR | 0o555, "link": stat.S_IFLNK | 0o777, "fifo": stat.S_IFIFO | 0o444}.get(n.kind, stat.S_IFREG | 0o444)
            return ATTR.pack(n.id | (1 << 62), 0, 0, t, t, t, 0, 0, 0, mode, 2 if n.kind == "dir" else 1, self.uid, self.gid, 0, 4096, 0)
        st = os.fstat(n.fd)
        return ATTR.pack(st.st_ino, st.st_size, st.st_blocks, int(st.st_atime), int(st.st_mtime), int(st.st_ctime), st.st_atime_ns % 10**9,
                         st.st_mtime_ns % 10**9, st.st_ctime_ns % 10**9, st.st_mode, st.st_nlink, st.st_uid, st.st_gid, st.st_rdev & 0xFFFFFFFF,
                         st.st_blksize, 0)

    def entry(self, n: Node) -> bytes:
        """What the sandbox found, with how long its kernel may keep it (DIR_S, CACHE_S: not at all)."""
        n.n += 1
        e = DIR_S if n.kind == "dir" else CACHE_S
        return ENTRY.pack(n.id, 0, e, CACHE_S, 0, 0) + self.attr(n)

    def magic(self, n: Node) -> str:
        if n.fd < 0 or n.kind not in ("file", "dir"):  # never through a link: it would be followed out here, with the person's rights
            raise OSError(errno.EPERM, n.path)
        return f"/proc/self/fd/{n.fd}"

    # --- serving --------------------------------------------------------------------------------------------------------------------------
    def serve(self) -> None:
        while self.fd >= 0:
            try:
                buf = os.read(self.fd, BUF)
            except InterruptedError:
                continue
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.EINTR, errno.EAGAIN):  # a request taken back (interrupted)
                    continue
                return  # ENODEV: unmounted
            if len(buf) < IN_HDR.size:
                continue
            ln, op, unique, nid, _, _, _, _, _ = IN_HDR.unpack_from(buf)
            body = buf[IN_HDR.size:ln]
            if op in NO_REPLY:
                with self.lock:
                    self.forget(op, nid, body)
                continue
            try:
                if op in (READ, WRITE):  # a read's bytes are moved outside the lock: one large read does not hold up every lookup
                    out = self.rw(op, body)
                else:
                    with self.lock:
                        out = self.handle(op, nid, body)
                err = 0
            except OSError as e:
                out, err = b"", -(e.errno or errno.EIO)
            except Exception:  # never a request left without an answer
                out, err = b"", -errno.EIO
            if op == DESTROY:
                err, out = 0, b""
            try:
                os.write(self.fd, OUT_HDR.pack(OUT_HDR.size + len(out), err, unique) + out)
            except OSError:
                pass
            if op == DESTROY:
                return

    def rw(self, op: int, body: bytes) -> bytes:
        """READ and WRITE of a handle (of a file, or of a mapping's pages): admitted at every use. A read is handed over only if, after the
        bytes were read, the file is still where it may be read (the bytes are read outside the lock, the admission is under it); a write is a
        change like any other: under the one lock, authorized, then made on the descriptor admitted."""
        fh, off, size = RW_IN.unpack_from(body)[:3]
        if op == READ:
            with self.lock:
                h = self.handles.get(fh)
                fd = self.handle_fd(h)
                if fd is None:
                    return b""  # an empty file laid where something is put over it
                fd = os.dup(fd)  # a RELEASE meanwhile closes the handle's, not this one
            try:
                out = os.pread(fd, size, off)
                with self.lock:
                    self.admit(h.node.path, fd)
            finally:
                os.close(fd)
            return out
        with self.lock:
            h = self.handles.get(fh)
            fd = self.handle_fd(h, write=True)
            return struct.pack("<II", self.change("write", obj=(h.node.path, fd), data=body[RW_IN.size:RW_IN.size + size], offset=off), 0)

    @staticmethod
    def handle_fd(h: "Handle | None", write: bool = False) -> int | None:
        if h is None:
            raise OSError(errno.EBADF, "")
        if h.kind == "syn":
            if write:
                raise OSError(errno.EACCES, h.node.path)
            return None
        if h.kind != "file" or h.fd < 0:
            raise OSError(errno.EBADF, "")
        return h.fd

    def forget(self, op: int, nid: int, body: bytes) -> None:
        pairs = [(nid, struct.unpack_from("<Q", body)[0])] if op == FORGET else \
            [struct.unpack_from("<QQ", body, 8 + 16 * i) for i in range(struct.unpack_from("<I", body)[0])] if op == BATCH_FORGET else []
        for i, k in pairs:
            n = self.nodes.get(i)
            if n is None or n.top or n.id == 1:
                continue
            n.n -= k
            if n.n <= 0:
                del self.nodes[i]
                if self.by_key.get(n.key) is n:
                    del self.by_key[n.key]
                if n.fd >= 0:
                    os.close(n.fd)

    def handle(self, op: int, nid: int, body: bytes) -> bytes:
        if op == INIT:
            major, minor, readahead, offered = struct.unpack_from("<IIII", body)
            if major != 7:
                raise OSError(errno.EPROTO, f"FUSE {major}")
            flags = (ASYNC_READ | ATOMIC_O_TRUNC | BIG_WRITES | AUTO_INVAL_DATA | PARALLEL_DIROPS | MAX_PAGES) & offered
            return INIT_OUT.pack(7, min(minor, 31), readahead, flags, 16, 12, MAX_WRITE, 1, MAX_WRITE // 4096, 0, 0, 0, *([0] * 6))
        if op == DESTROY:
            return b""
        n = self.node(nid)
        if op == LOOKUP:
            return self.entry(self.child(n, body.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")))
        if op == GETATTR:
            self.used(n)  # a file of a folder that became a repository has no attributes to show either (a cached read asks for them first)
            return ATTR_OUT.pack(CACHE_S, 0, 0) + self.attr(n)
        if op == SETATTR:  # each change through the authority (an object, admitted as what it is: a folder too, review 46b, finding 3)
            return self.setattr(n, body)
        if op == READLINK:
            if n.kind != "link" or n.fd < 0:
                raise OSError(errno.EINVAL, n.path)
            self.used(n)
            buf = ctypes.create_string_buffer(4096)
            r = _libc.readlinkat(n.fd, b"", buf, 4096)
            if r < 0:
                raise OSError(ctypes.get_errno(), n.path)
            return buf.raw[:r]
        if op in (OPEN, OPENDIR):
            flags = struct.unpack_from("<I", body)[0]
            return self.open(n, flags, op == OPENDIR)
        if op == READDIR:
            fh, off, size = RW_IN.unpack_from(body)[:3]
            return self.readdir(n, fh, off, size)
        if op in (RELEASE, RELEASEDIR):
            h = self.handles.pop(struct.unpack_from("<Q", body)[0], None)
            if h is not None and h.fd >= 0:
                os.close(h.fd)
                h.fd = -1
            return b""
        if op == FLUSH:
            return b""  # every write was made when it was asked (no write-back here)
        if op in (FSYNC, FSYNCDIR):  # review 44b, finding 4: the file's or the folder's own descriptor synced on the disk; its failure is the caller's
            fh, fl = struct.unpack_from("<QI", body)
            h = self.handles.get(fh)
            if h is None:
                raise OSError(errno.EBADF, n.path)
            if h.kind == "syn":
                return b""  # an empty one laid there: nothing of it is on a disk
            if h.fd < 0 or h.kind != ("dir" if op == FSYNCDIR else "file"):
                raise OSError(errno.EBADF, n.path)
            self.used(h.node)
            (os.fdatasync if fl & 1 and op == FSYNC else os.fsync)(h.fd)
            return b""
        if op == STATFS:
            s = os.statvfs(self.magic(n) if not n.syn and n.kind in ("file", "dir") else self.magic(self.nodes[2]))
            return STATFS_OUT.pack(s.f_blocks, s.f_bfree, s.f_bavail, s.f_files, s.f_ffree, s.f_bsize, s.f_namemax, s.f_frsize, 0, 0, 0, 0, 0, 0, 0)
        # --- changes: each AUTHORIZED first (target, used, not_apart), then MADE by one call on what was admitted (module docstring) -------
        if op == CREATE:
            flags, mode, umask, _ = struct.unpack_from("<IIII", body)
            name = body[16:].split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            h, path = self.created(n, name, flags, mode & ~umask & 0o7777)
            try:
                if not flags & os.O_NONBLOCK:
                    fcntl.fcntl(h, fcntl.F_SETFL, fcntl.fcntl(h, fcntl.F_GETFL) & ~os.O_NONBLOCK)
                c = self.real(os.open(f"/proc/self/fd/{h}", os.O_PATH | os.O_CLOEXEC), path, False)  # the node: that inode, no name walked again
            except BaseException:
                os.close(h)
                raise
            fh = self.next_fh
            self.next_fh += 1
            self.handles[fh] = Handle("file", c, h)
            return self.entry(c) + OPEN_OUT.pack(fh, 0, 0)
        if op == MKDIR:
            mode, umask = struct.unpack_from("<II", body)
            name = body[8:].split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            self.change("mkdir", at=(n, name), mode=mode & ~umask & 0o7777)
            return self.entry(self.found(n, name, "dir"))
        if op == MKNOD:
            mode, _, umask, _ = struct.unpack_from("<IIII", body)
            name = body[16:].split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            if not (stat.S_ISREG(mode) or stat.S_ISFIFO(mode)):
                raise OSError(errno.EPERM, name)
            self.change("mknod", at=(n, name), mode=mode & ~umask)
            return self.entry(self.found(n, name, "fifo" if stat.S_ISFIFO(mode) else "file"))
        if op == SYMLINK:
            name, link = (x.decode("utf-8", "surrogateescape") for x in body.split(b"\0")[:2])
            self.change("symlink", at=(n, name), link=link)
            return self.entry(self.found(n, name, "link"))
        if op == LINK:
            old = self.node(struct.unpack_from("<Q", body)[0])
            name = body[8:].split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            if old.kind != "file" or old.syn:
                raise OSError(errno.EPERM, name)
            self.change("link", at=(n, name), source=old)  # a file of a folder that became a repository is not linked out of it
            old.n += 1
            return ENTRY.pack(old.id, 0, 0, 0, 0, 0) + self.attr(old)
        if op in (UNLINK, RMDIR):
            name = body.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            self.change("rmdir" if op == RMDIR else "unlink", at=(n, name))
            return b""
        if op in (RENAME, RENAME2):
            new, flags = (struct.unpack_from("<Q", body)[0], 0) if op == RENAME else struct.unpack_from("<QI", body)
            names = body[8 if op == RENAME else 16:].split(b"\0")
            a, b = names[0].decode("utf-8", "surrogateescape"), names[1].decode("utf-8", "surrogateescape")
            if flags & ~(RENAME_NOREPLACE | RENAME_EXCHANGE):
                raise OSError(errno.EINVAL, a)
            dest = self.node(new)
            self.change("rename", at=(n, a), to=(dest, b), flags=flags)  # what it replaces, or is exchanged with, is an "entry" too
            spath, dpath = os.path.join(n.path, a), os.path.join(dest.path, b)
            moved = [(x, dpath + x.path[len(spath):]) for x in self.nodes.values() if not x.syn and not x.top and within(x.path, [spath])]
            if flags & RENAME_EXCHANGE:  # and what was at the new name is at the old one
                moved += [(x, spath + x.path[len(dpath):]) for x in self.nodes.values() if not x.syn and not x.top and within(x.path, [dpath])]
            for x, p in moved:  # what the sandbox found below the old name is found below the new one
                x.path = p
            return b""
        if op == FALLOCATE:
            fh, off, length, mode = struct.unpack_from("<QQQI", body)
            h = self.handles.get(fh)
            if h is None or h.kind != "file" or h.fd < 0 or mode:
                raise OSError(errno.EOPNOTSUPP, "")
            self.change("allocate", obj=(h.node.path, h.fd), offset=off, length=length)
            return b""
        raise OSError(errno.ENOSYS, str(op))  # xattrs, access, locks, ioctl, poll, lseek, copy_file_range, statx: the kernel does without

    def open(self, n: Node, flags: int, folder: bool) -> bytes:
        if n.syn:
            if folder != (n.kind == "dir") or flags & (os.O_WRONLY | os.O_RDWR):
                raise OSError(errno.EACCES, n.path)
            h = Handle("syn", n)
        elif folder:
            if n.kind != "dir":
                raise OSError(errno.ENOTDIR, n.path)
            fd = os.open(self.magic(n), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)  # the folder itself, held: what its sync syncs
            try:
                self.used(n, inside=True)
            except BaseException:
                os.close(fd)
                raise
            h = Handle("dir", n, fd)
        else:
            if n.kind != "file":
                raise OSError(errno.EACCES, n.path)
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC) and not self.writes(n.path):
                raise OSError(errno.EROFS, n.path)
            # acquired WITHOUT what it would change (O_TRUNC), admitted, and only then cut, on the descriptor admitted (review 45b, finding 2:
            # until then the file was truncated by the open, and the open refused after)
            fl = (flags & ~(os.O_CREAT | os.O_EXCL | os.O_NOCTTY | os.O_NOFOLLOW | os.O_TRUNC | getattr(os, "O_DIRECT", 0))) | os.O_CLOEXEC
            fd = os.open(self.magic(n), fl)
            try:
                self.used(n)  # acquired, then admitted
                if flags & os.O_TRUNC:
                    self.change("size", obj=(n.path, fd), size=0)
            except BaseException:
                os.close(fd)
                raise
            h = Handle("file", n, fd)
        fh = self.next_fh
        self.next_fh += 1
        self.handles[fh] = h
        return OPEN_OUT.pack(fh, 0, 0)

    def readdir(self, n: Node, fh: int, off: int, size: int) -> bytes:
        h = self.handles.get(fh)
        if h is None or h.kind == "file":
            raise OSError(errno.EBADF, "")
        if h.kind == "dir" and (h.ents is None or off == 0):
            ents = [(".", n.id, stat.S_IFDIR), ("..", 1, stat.S_IFDIR)]
            try:
                d = os.open(self.magic(n), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    with os.scandir(d) as it:
                        for e in it:
                            t = stat.S_IFDIR if e.is_dir(follow_symlinks=False) else stat.S_IFLNK if e.is_symlink() else stat.S_IFREG
                            ents.append((e.name, e.inode(), t))
                finally:
                    os.close(d)
                self.used(n, inside=True)  # listed, then admitted: one that became a repository of its own (or lies in one) lists nothing
            except OSError:
                ents = ents[:2]
            h.ents = ents
        elif h.kind == "syn" and h.ents is None:
            ents = [(".", n.id, stat.S_IFDIR), ("..", 1, stat.S_IFDIR)]
            if n.id == 1:
                ents += [(str(i), 0, stat.S_IFDIR) for i in range(len(self.tops))]
            elif n.kind == "dir":
                ents += [(x, 0, stat.S_IFREG if self.ways.get(os.path.join(n.path, x)) == "file" else stat.S_IFDIR) for x in self.toward(n.path)]
            h.ents = ents
        ents = h.ents or []
        out = b""
        for i in range(off, len(ents)):
            name, ino, t = ents[i]
            raw = name.encode("utf-8", "surrogateescape")
            rec = DIRENT.pack(ino or 1, i + 1, len(raw), t >> 12) + raw
            rec += b"\0" * (-len(rec) % 8)
            if len(out) + len(rec) > size:
                break
            out += rec
        return out

    def setattr(self, n: Node, body: bytes) -> bytes:
        valid, _, fh, size, _, atime, mtime, _, atns, mtns, _, mode, _, uid, gid, _ = SETATTR_IN.unpack_from(body)
        if n.syn or n.fd < 0:
            raise OSError(errno.EACCES, n.path)
        if valid & (F_MODE | F_UID | F_GID | F_SIZE | F_ATIME | F_MTIME) and not self.writes(n.path):
            raise OSError(errno.EROFS, n.path)
        if valid & (F_UID | F_GID):
            raise OSError(errno.EPERM, n.path)
        self.magic(n)  # a file or a folder: never a link (it would be followed out here)
        if not valid & (F_MODE | F_SIZE | F_ATIME | F_MTIME):
            self.used(n)  # nothing to change: what it is now, admitted as GETATTR admits it
        # each change through THE authority: the object admitted as what it is (a folder held, its own mark included: review 46b, finding 3)
        if valid & F_MODE:
            self.change("mode", obj=(n.path, n.fd), mode=stat.S_IMODE(mode))
        if valid & F_SIZE:  # the handle's own descriptor, or the node's inode (its /proc/self/fd name)
            h = self.handles.get(fh) if valid & F_FH else None
            if h is not None and h.kind == "file" and h.fd >= 0:
                self.change("size", obj=(h.node.path, h.fd), size=size)
            else:
                if n.kind != "file":
                    raise OSError(errno.EISDIR, n.path)
                self.change("size", obj=(n.path, n.fd), size=size)
        if valid & (F_ATIME | F_MTIME):
            st = os.fstat(n.fd)
            now = time.time_ns()
            a = now if valid & F_ATIME_NOW else atime * 10**9 + atns if valid & F_ATIME else st.st_atime_ns
            m = now if valid & F_MTIME_NOW else mtime * 10**9 + mtns if valid & F_MTIME else st.st_mtime_ns
            self.change("times", obj=(n.path, n.fd), ns=(a, m))
        return ATTR_OUT.pack(0, 0, 0) + self.attr(n)


def enter(mnt: str, sock: int, argv: list[str], host_why: str = "") -> int:
    """A user and mount namespace of the sandbox's own (the person's ids mapped to themselves), the view mounted there at `mnt`, its
    descriptor sent to the kernel's process (over `sock`), which serves it; then bwrap: the view lives as long as the sandbox, seen by
    nothing else."""
    uid, gid = os.getuid(), os.getgid()
    try:
        if _libc.unshare(CLONE_NEWUSER | CLONE_NEWNS) != 0:
            raise OSError(ctypes.get_errno(), "unshare")
        for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
            with open(f"/proc/self/{name}", "w") as f:
                f.write(text)
        if _libc.mount(None, b"/", None, MS_REC | MS_SLAVE, None) != 0:
            raise OSError(ctypes.get_errno(), "mount --make-rslave /")
        fd = os.open("/dev/fuse", os.O_RDWR | os.O_CLOEXEC)
        opts = f"fd={fd},rootmode=40000,user_id={uid},group_id={gid},default_permissions".encode()
        if _libc.mount(b"capkit-view", mnt.encode(), b"fuse.capkit", MS_NOSUID | MS_NODEV, opts) != 0:
            raise OSError(ctypes.get_errno(), "mount")
        with socket.socket(fileno=sock) as s:
            socket.send_fds(s, [b"v"], [fd])
        os.close(fd)
    except OSError as e:
        sys.stderr.write(f"fence: BOUNDARY_UNSERVED: not started, what it would see cannot be served: the host could not mount it ({host_why}), "
                         f"nor a namespace of the sandbox's own: {os.strerror(e.errno or 0)} ({e.strerror})\n")
        return 2
    os.execv(argv[0], argv)


def settle(base: str) -> None:
    """Views left by a process that ended without unmounting them (killed with its unit): unmounted, their folders removed."""
    if not os.path.isdir(base):
        return
    try:
        with open("/proc/self/mountinfo") as f:
            mounted = {line.split()[4].replace("\\040", " ") for line in f}
    except OSError:
        mounted = set()
    for name in os.listdir(base):
        p = os.path.join(base, name)
        pid = name.split("-", 1)[0]
        if not pid.isdigit() or os.path.exists(f"/proc/{pid}") and int(pid) != os.getpid():
            continue
        if int(pid) == os.getpid():
            continue
        if p in mounted:
            subprocess.run([FUSERMOUNT, "-u", "-z", "--", p], env={"PATH": "/usr/bin:/bin"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        try:
            os.rmdir(p)
        except OSError:
            pass


# --- a sandbox's command, its shared folders served ---------------------------------------------------------------------------------------
BIND2 = {"--bind", "--bind-try", "--ro-bind", "--ro-bind-try", "--dev-bind", "--dev-bind-try"}
ARITY = {**{k: 2 for k in BIND2}, "--bind-fd": 2, "--ro-bind-fd": 2, "--symlink": 2, "--setenv": 2, "--chmod": 2, "--file": 2, "--bind-data": 2,
         "--ro-bind-data": 2,
         **{k: 1 for k in ("--dir", "--tmpfs", "--proc", "--dev", "--mqueue", "--remount-ro", "--chdir", "--unsetenv", "--uid", "--gid", "--hostname",
                           "--perms", "--size", "--seccomp", "--add-seccomp-fd", "--args", "--lock-file", "--sync-fd", "--info-fd", "--json-status-fd",
                           "--block-fd", "--userns-block-fd", "--exec-label", "--file-label", "--cap-add", "--cap-drop", "--userns", "--userns2",
                           "--pidns", "--argv0", "--overlay-src")}}


def options(bw: list[str], start: int) -> list[tuple[int, str, list[str]]]:
    """bwrap's options from `start` (just after its own name) to its "--": (index, option, arguments)."""
    out, i = [], start
    while i < len(bw) and bw[i] != "--":
        k = ARITY.get(bw[i], 0)
        out.append((i, bw[i], bw[i + 1:i + 1 + k]))
        i += 1 + k
    return out


def system_places() -> list[str]:
    """What every sandbox binds as it is: the system's folders (root's: nobody but root puts a link there)."""
    from capkit.boundary import MERGED, SYSTEM
    return [*SYSTEM, *MERGED, "/sys", "/var/cache/fontconfig", "/run/systemd/resolve", "/proc", "/dev"]


def shared_tops(bw: list[str], start: int, kernel_root: str, extra=(), fixed=()) -> list[str]:
    """The folders the command binds that may gain a child behind the kernel's back: every folder bound, but the system's (bound as they are
    by every sandbox: SYSTEM) and the kernel's own under its root; outermost only. (What viewed serves; a link is no folder here.)"""
    fixed = [*system_places(), os.path.realpath(kernel_root), *fixed]
    cands = set(os.path.normpath(x) for x in extra)
    for _, o, a in options(bw, start):
        if o in BIND2 and os.path.isdir(a[0]) and not os.path.islink(a[0]) and not within(os.path.normpath(a[0]), fixed):
            cands.add(os.path.normpath(a[0]))
    return sorted(x for x in cands if not any(y != x and within(x, [y]) for y in cands))


def ways_of(bw: list[str], start: int, tops, files=()) -> dict[str, str]:
    """Where the command lays something inside a served folder (not the folders themselves): a place it needs there. `files`: the sources
    held that are files."""
    out = {}
    for _, o, a in options(bw, start):
        if o in BIND2 or o in ("--bind-fd", "--ro-bind-fd", "--dir", "--tmpfs", "--file", "--ro-bind-data", "--bind-data"):
            dest = os.path.normpath(a[-1])
            if dest in tops or not any(within(dest, [t]) for t in tops):
                continue
            src = os.path.normpath(a[0]) if o in BIND2 else None
            kind = "file" if src in files or (o in BIND2 and src not in files and within(src, system_places()) and os.path.exists(src)
                                              and not os.path.isdir(src)) or o in ("--file", "--ro-bind-data", "--bind-data") else "dir"
            out[dest] = kind
    return out


def viewed(bw: list[str], start: int, *, base: str, kernel_root: str, keep=(), named=(), fixed=()) -> tuple[View, list[str]]:
    """THE one way a sandbox's command gets what it is shown (every start: a server, a probe, a version's tests, a build, git): `bw` (bwrap
    and its options from `start`; what runs bwrap before it) with every place it binds that is not the system's HELD (pin: found from /, no
    link followed on the way, the moment the command is read; review 44b, finding 1) and from then on given by its descriptor alone: a folder
    that may gain a child behind the kernel's back, and what is bound inside one, is served by a View (started); the kernel's own folders and
    single files are bound by bwrap from the descriptor (--bind-fd), never by their names again. A place that is a link now, or lies behind
    one, is not what was approved by its name: Refused, nothing starts (a link put where an approved folder was would lead elsewhere). A
    `-try` place that is not there is left out. The View (closed when the sandbox ended) holds every descriptor; what runs bwrap is given
    them (pass_fds), and edge.py, where it runs in front of bwrap, carries them on (--carry, review 44b, finding 8)."""
    system = system_places()
    kernel = [os.path.realpath(kernel_root), *(os.path.normpath(x) for x in fixed)]
    held, files, gone = {}, set(), set()
    try:
        for _, o, a in options(bw, start):
            if o not in BIND2:
                continue
            src = os.path.normpath(a[0])
            if within(src, system) or src in held or src in gone:
                continue
            try:
                held[src] = pin(src)
            except FileNotFoundError:
                if not o.endswith("-try"):
                    raise Refused(f"{src} cannot be shown: it is not there") from None
                gone.add(src)
                continue
            except OSError as e:
                raise Refused(f"{src} is not what was approved by its name (a link on its way since: {e.strerror or e}): it is not shown") from None
            if not stat.S_ISDIR(os.fstat(held[src]).st_mode):
                files.add(src)
        cands = [x for x in held if x not in files and not within(x, kernel)]
        tops = sorted(x for x in cands if not any(y != x and within(x, [y]) for y in cands))
        inner = [x for x in held if any(within(x, [t]) for t in tops)]
        rw = [os.path.normpath(a[0]) for _, o, a in options(bw, start) if o in BIND2 and not o.startswith("--ro-")]
        pins = {x: held.pop(x) for x in inner}
    except BaseException:
        for fd in held.values():
            os.close(fd)
        raise
    v = View(base, tops, own=inner, named=[*inner, *(x for x in named if any(within(x, [t]) for t in tops))], ways=ways_of(bw, start, tops, files),
             keep=keep, writable=[x for x in rw if any(within(x, [t]) for t in tops)], pins=pins)
    try:
        v.start()
        ops, end = options(bw, start), start
        out = list(bw[:start])
        for i, o, a in ops:
            end = i + 1 + len(a)
            src = os.path.normpath(a[0]) if o in BIND2 else None
            if src is None or within(src, system):
                out += [o, *a]
            elif src in gone:
                continue
            elif (top := next((t for t in tops if within(src, [t])), None)) is not None:
                out += [o, v.at(top) + src[len(top):], a[1]]  # from the view: what is held there, decided at every lookup
            else:
                fd = os.dup(held[src])  # bwrap binds the descriptor (and closes it): one each
                v.carried.append(fd)
                out += ["--ro-bind-fd" if o.startswith("--ro-") else "--bind-fd", str(fd), a[1]]
        out += bw[end:]
        at = start - 1  # bwrap
        out[at:at] = v.prefix()  # bwrap run by `enter` where the view is mounted in the sandbox's own namespaces
        carry = v.pass_fds()
        if carry and at > 0:  # what runs in front of bwrap (the edge) carries them on, and closes its own (edge.py --carry)
            k = next((j for j in range(at) if out[j].endswith("/capkit/edge.py")), None)
            if k is None:
                raise Refused(f"what runs in front of the sandbox ({os.path.basename(out[0])}) cannot hand it what it is shown")
            out[k + 1:k + 1] = ["--carry", ",".join(map(str, carry))]
        return v, out
    except BaseException:
        v.close()
        raise
    finally:
        for fd in held.values():
            os.close(fd)


if __name__ == "__main__" and len(sys.argv) > 5 and sys.argv[1] == "--enter" and sys.argv[5] == "--":
    sys.exit(enter(sys.argv[2], int(sys.argv[3]), sys.argv[6:], sys.argv[4]))
