"""The source boundary of a build: what it may read, it reads inside a sandbox that holds nothing else (2026-12-15, review 39b, findings 1 to 4;
review 40b, findings 3 to 5).

A build may read its project, the system and the kernel's own folders. Anything else is read only after the person said yes to it by name, and then
only as a private copy taken under that yes (a snapshot), laid at the place it was copied from. Nothing decides this inside the kernel's own
process: discovery, git and every copy run in bubblewrap, where a path that is not mounted does not exist. Code that follows a path the boundary
does not hold finds nothing there, whatever does the looking (python, a native library, git, a program it starts).

`mounts` is the one mount list every sandbox of a build is made from; `run` starts one. The other helpers run inside: `nested` finds the separate
projects below a folder (the kernel hides each with an empty folder in every sandbox that shows that folder: capctl.view), `copy_root` takes a
snapshot, `commit` records a work tree in git with plumbing that runs nothing of a project's own.

THE HOST SIDE (2026-12-15, review 41b, findings 2 and 3). What the kernel itself does outside every sandbox goes through two doors here, and no
other: a program it runs is one of HOST, by its absolute path, in host_env (nothing of a caller's environment, no search path: host_run,
host_popen, host_check); a file of a draft or a project it reads or writes is opened from / one name at a time, none of them followed if it is a
link (open_nofollow, read_nofollow, files_below, put_back): a name an agent swapped for a link to another project between a look and a read
opens nothing (ELOOP / ENOTDIR), instead of opening what the link leads to."""
from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
import zlib

BWRAP = "/usr/bin/bwrap"
# THE HOST-HELPER AUTHORITY (review 41b, finding 2; review 43b, finding 5). Every fixed program kernel code starts outside a sandbox, by its absolute
# path: none is found on a search path, which an agent's folder may lead. That is the kernel's own (capctl, the launcher) and the GUI host's
# (gui_host.py: the nested screen, its window manager, the two X tools it asks, and the system python its control bar runs on). The application a
# person approved is not one of these: it is started by its own absolute path, in the environment it was given (gui_host.py, units.py).
HOST = {"bwrap": BWRAP, "systemctl": "/usr/bin/systemctl", "systemd-run": "/usr/bin/systemd-run", "env": "/usr/bin/env", "python3": "/usr/bin/python3",
        "Xephyr": "/usr/bin/Xephyr", "openbox": "/usr/bin/openbox", "xdpyinfo": "/usr/bin/xdpyinfo", "wmctrl": "/usr/bin/wmctrl"}
# What a helper may be told beyond host_env, by name: which screen it is on and how large it draws, its language, and that it uses no GPU. Nothing
# that decides what code runs (PATH, LD_*, PYTHON*, GCONV_PATH, a bus address of another kind, ...) can be among it.
HOST_MORE = re.compile(r"DISPLAY|XAUTHORITY|GDK_SCALE|GDK_DPI_SCALE|LANG|LANGUAGE|LC_[A-Z]+|CUDA_VISIBLE_DEVICES|NVIDIA_VISIBLE_DEVICES|"
                       r"__NV_PRIME_RENDER_OFFLOAD|__GLX_VENDOR_LIBRARY_NAME|LIBGL_ALWAYS_SOFTWARE|GALLIUM_DRIVER")


def host_env(home: str | None = None, more: dict | None = None) -> dict:
    """THE environment of every program the kernel runs outside a sandbox: named here, nothing inherited but where the user manager is (and that only
    as a folder and a plain socket address: a D-Bus address of another transport, unixexec: among them, would start a program), and `more`, whose
    names HOST_MORE allows (ValueError otherwise)."""
    uid_run = f"/run/user/{os.getuid()}"
    run = os.environ.get("XDG_RUNTIME_DIR") or uid_run
    run = run if os.path.isabs(run) and ":" not in run else uid_run
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or ""
    bus = bus if re.fullmatch(r"unix:path=/[^,;:=]+", bus) else f"unix:path={run}/bus"
    env = {"PATH": "/usr/bin:/bin", "HOME": home or pwd.getpwuid(os.getuid()).pw_dir, "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": run,
           "DBUS_SESSION_BUS_ADDRESS": bus}
    for k, x in (more or {}).items():
        if not HOST_MORE.fullmatch(str(k)):
            raise ValueError(f"a program the kernel runs outside a sandbox is not given {k}: only {HOST_MORE.pattern.replace('|', ', ')}")
        env[k] = str(x)
    return env


def host_check(argv) -> list[str]:
    """`argv` if it starts one of HOST by its absolute path; ValueError otherwise (a name, a relative path, a program of somebody else's)."""
    argv = list(argv)
    if not argv or argv[0] not in HOST.values():
        raise ValueError(f"the kernel runs outside a sandbox only {', '.join(sorted(HOST.values()))} by their paths, not {argv[:1]}")
    return argv


def host_run(argv, *, home: str | None = None, more: dict | None = None, **kw) -> subprocess.CompletedProcess:
    """One of HOST, by its path, in host_env."""
    return subprocess.run(host_check(argv), env=host_env(home, more), **kw)


def host_popen(argv, *, home: str | None = None, more: dict | None = None, **kw) -> subprocess.Popen:
    args = host_check(argv)
    env = host_env(home, more)
    # Xephyr on a software-only display must not initialize the discrete GPU.
    # The manifest path is fixed here, never supplied by a session or its app.
    mesa = "/usr/share/glvnd/egl_vendor.d/50_mesa.json"
    if (args[0] == HOST["Xephyr"] and os.path.isfile(mesa)
            and (env.get("LIBGL_ALWAYS_SOFTWARE") == "1" or os.environ.get("LIBGL_ALWAYS_SOFTWARE") == "1")):
        env["__EGL_VENDOR_LIBRARY_FILENAMES"] = mesa
    return subprocess.Popen(args, env=env, **kw)


def stop_units(prefix: str, *, home: str | None = None) -> None:
    """Every unit a start under `prefix` made (the launcher names each `<prefix>-<random>`: launch.py), stopped."""
    host_run([HOST["systemctl"], "--user", "stop", f"{prefix}-*.service", f"{prefix}.service"], home=home, capture_output=True, timeout=60)


_DIR = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
SWAPPED = (errno.ELOOP, errno.ENOTDIR, errno.ENOENT)  # a name that is a link now, or is gone: what it leads to was not opened


def open_nofollow(path: str, flags: int = os.O_RDONLY, mode: int = 0o600) -> int:
    """`path` (absolute) opened from / one name at a time, none of them followed if it is a link: a folder on the way that is a link is ENOTDIR,
    the last name that is one is ELOOP. Nothing a link leads to is opened. A caller gives the real path of the folder it starts from
    (os.path.realpath of what the kernel chose) and the names below it as they are."""
    path = os.path.normpath(path)
    if not os.path.isabs(path):
        raise ValueError(f"{path} is not an absolute path")
    names = [x for x in path.split(os.sep) if x]
    fd = os.open("/", _DIR)
    try:
        for name in names[:-1]:
            up, fd = fd, os.open(name, _DIR, dir_fd=fd)
            os.close(up)
        if not names:
            return os.open(".", flags | os.O_CLOEXEC, dir_fd=fd)
        return os.open(names[-1], flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=fd)
    finally:
        os.close(fd)


def _read_fd(fd: int) -> bytes:
    parts = []
    while True:
        part = os.read(fd, 1 << 20)
        if not part:
            return b"".join(parts)
        parts.append(part)


def read_nofollow(path: str) -> bytes:
    """The bytes of the regular file at `path` (open_nofollow; it does not wait on a pipe): OSError for a link, a folder, a pipe, a device."""
    fd = open_nofollow(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a file")
        return _read_fd(fd)
    finally:
        os.close(fd)


def files_below(top: str, skip_top=()) -> dict[str, tuple[int, bytes]]:
    """{relative path: (mode, bytes)} of every regular file below the folder `top` (open_nofollow), each opened from the descriptor of its folder
    with no link followed: a name that is a link, or turns into one between the listing and the open, is not opened and not in it. `skip_top`:
    names in `top` itself left out (.git)."""
    out = {}

    def walk(fd: int, rel: str) -> None:
        for name in sorted(os.listdir(fd)):
            if not rel and name in skip_top:
                continue
            at = f"{rel}/{name}" if rel else name
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except OSError as e:
                    if e.errno not in SWAPPED:
                        raise
                    continue  # it became a link (ENOTDIR / ELOOP) or went: nothing of it is opened
                try:
                    walk(sub, at)
                finally:
                    os.close(sub)
            elif stat.S_ISREG(info.st_mode):
                try:
                    f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
                except OSError as e:
                    if e.errno not in SWAPPED:
                        raise
                    continue  # it became a link (ELOOP) or went
                try:
                    now = os.fstat(f)
                    if stat.S_ISREG(now.st_mode):
                        out[at] = (stat.S_IMODE(now.st_mode), _read_fd(f))
                finally:
                    os.close(f)

    fd = open_nofollow(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        walk(fd, "")
    finally:
        os.close(fd)
    return out


def _place(fd: int, rel: str, mode: int, data: bytes) -> None:
    """The file `rel` below the folder open at `fd` made `data`: each folder on the way opened (or made) from the one before with no link followed,
    whatever is at its name taken away as a name (a link is not followed, what it leads to is not touched), the file made new (O_EXCL)."""
    *ups, name = rel.split("/")
    dfd = os.dup(fd)
    try:
        for up in ups:
            try:
                nxt = os.open(up, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            except FileNotFoundError:
                os.mkdir(up, 0o755, dir_fd=dfd)
                nxt = os.open(up, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
        try:
            if not stat.S_ISDIR(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                os.unlink(name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        try:
            write_all(out, data)
            os.fchmod(out, mode)
        finally:
            os.close(out)
    finally:
        os.close(dfd)


def write_below(top: str, rel: str, data: bytes, mode: int = 0o644) -> None:
    """A file of a draft written on the kernel's side: `top` reached by open_nofollow, `rel` below it by _place. A name an agent made a link (to
    another project's file or folder) is replaced, never written through (2026-12-15, review 41b, finding 3)."""
    fd = open_nofollow(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _place(fd, rel, mode, data)
    finally:
        os.close(fd)


def put_back(top: str, before: dict[str, tuple[int, bytes]], skip_top=()) -> None:
    """The regular files below the folder `top` made what `before` (files_below) says, with no link followed: every name is opened from the
    descriptor of its folder; a file that is not in `before` is taken away, a link is left where it is unopened, a name of `before` that is
    something else now is replaced by the file it was (the link itself goes; what it leads to is not touched)."""
    fd = open_nofollow(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        def clear(dfd: int, rel: str) -> None:
            for name in os.listdir(dfd):
                if not rel and name in skip_top:
                    continue
                at = f"{rel}/{name}" if rel else name
                info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
                    try:
                        clear(sub, at)
                    finally:
                        os.close(sub)
                elif stat.S_ISREG(info.st_mode) and at not in before:
                    os.unlink(name, dir_fd=dfd)
        clear(fd, "")
        for rel, (mode, data) in sorted(before.items()):
            _place(fd, rel, mode, data)
    finally:
        os.close(fd)


# What the system is (capctl.system): what its package manager installed. /usr is mounted with what no package installed hidden; /etc as it is. /opt
# is not: what lies there was installed by somebody, not by the package manager, and is asked about by name like any other folder.
SYSTEM = ("/usr", "/etc", "/nix", "/snap")
MERGED = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
# A folder below a project with one of these is a project of its own: a repository of its own (.git, a folder or the file of a worktree or a
# submodule; .hg), which is what OpenCode itself takes a project to be (core/src/project.ts: markers ".git", ".hg"). Nothing else says so: not
# what the project above declares (workspaces, members: the project would decide what is its own, review 40b, finding 3), not the name of the
# folder it lies in (node_modules, vendor, a virtual environment: every folder is looked into), and not a build tool's file, which every package
# a project installed for itself has too. It may be somebody else's, put there by them: nothing of it is read before the person says so by its name.
PROJECT_MARKS = (".git", ".hg")
# What runs code in git, by its configuration: none of it is let run. Hooks, the file-system monitor, signing, maintenance and the trace targets are
# switched off on the command line, which git reads after the repository's own configuration. Filters and the other drivers a repository selects
# by path (.gitattributes) are never reached, whatever git's version: the kernel runs only git commands that apply none (rev-parse, ls-files,
# init, hash-object --no-filters, mktree, commit-tree, update-ref, read-tree without a checkout); `commit` is made of those (review 40b, finding 5:
# GIT_ATTR_SOURCE, which kept `git add` from selecting a filter, is ignored by git before 2.42).
GIT_OFF = ("core.hooksPath=/dev/null", "core.fsmonitor=false", "core.attributesFile=/dev/null", "core.editor=:", "sequence.editor=:", "core.pager=cat",
           "commit.gpgSign=false", "tag.gpgSign=false", "gc.auto=0", "maintenance.auto=false", "core.sshCommand=false", "credential.helper=",
           "core.askPass=", "diff.external=", "protocol.allow=never", "trace2.normalTarget=", "trace2.perfTarget=", "trace2.eventTarget=",
           "core.untrackedCache=false", "user.name=opencode-capability", "user.email=capability@localhost")
# The git commands the kernel runs: none of them applies a filter, a diff or merge driver, or a textconv (a repository's attributes select those).
# Of ls-files, read-tree and hash-object only what reads no content through a filter: ls-files --modified compares a file with the index (through its
# clean filter), read-tree -u checks out (through its smudge filter), hash-object hashes through the clean filter unless told not to.
GIT_PLAIN = {"init": None, "rev-parse": None, "mktree": None, "commit-tree": None, "update-ref": None,
             "cat-file": set(),  # `cat-file blob <id>`: an object's bytes as they are stored (--filters / --textconv refused)
             "merge-base": {"--is-ancestor"},  # whether a commit is in a branch's history: no content is read
             "ls-files": {"-z", "--cached", "--others", "--exclude-standard", "--full-name", "--error-unmatch", "--stage"}, "read-tree": {"-q"},
             "hash-object": {"-w", "--no-filters", "--stdin", "--stdin-paths", "-t"},
             "update-index": {"-z", "--index-info"}}  # entries given as they are (mode, object, stage, path): nothing is read or hashed


def within(path: str, folders) -> bool:
    return any(path == f or path.startswith(f.rstrip(os.sep) + os.sep) for f in folders)


def mounts(*, own=(), ro=(), rw=(), hidden=(), snapshots=None, usr_hidden=(), usr_hidden_files=(), empty: str | None = None, home: str | None = None) -> list[str]:
    """The bwrap arguments of a sandbox of the build: the system, read-only; the kernel's own folders (`own`, read-only); `ro` and `rw`; an empty
    folder over each of `hidden`; and each snapshot {where it was copied from: the copy} laid read-only at the place it was copied from. A deeper
    mount goes over a shallower one; at the same depth the kernel's own and the snapshots go over a hidden folder, and that over a project."""
    bw = []
    for p in SYSTEM:
        bw += ["--ro-bind-try", p, p]
    for p in usr_hidden:  # in /usr, what no package installed (/usr/local …): a folder like any other
        bw += ["--tmpfs", p]
    for p in usr_hidden_files if empty else ():
        bw += ["--ro-bind-try", empty, p]
    for p in MERGED:
        bw += ["--symlink", os.readlink(p), p] if os.path.islink(p) else ["--ro-bind-try", p, p]
    bw += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    if home:
        bw += ["--dir", home]
    layered = [*((p, 0, ["--ro-bind-try", p, p]) for p in ro), *((p, 1, ["--tmpfs", p]) for p in hidden),
               *((p, 2, ["--ro-bind-try", p, p]) for p in own), *((p, 2, ["--bind", p, p]) for p in rw),
               *((to, 3, ["--ro-bind", copy, to]) for to, copy in (snapshots or {}).items())]
    for _, _, args in sorted(layered, key=lambda x: (x[0].rstrip("/").count("/"), x[1], x[0])):
        bw += args
    return bw


def run(inner: list[str], bw: list[str], *, env: dict, stdin: str | None = None, cwd: str = "/", timeout: float = 3600, net: bool = False,
        prefix=(), pass_fds=()) -> subprocess.CompletedProcess:
    """`inner` in a sandbox made of `bw`: no network, its own process tree (no /proc of the host's processes, which would lead out), ended with the
    process that started it, in a session of its own, with only the environment given. `prefix`: what runs bwrap (viewfs.enter)."""
    argv = [*prefix, BWRAP, *bw, "--unshare-all", *(["--share-net"] if net else []), "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
            *(x for k, v in sorted(env.items()) for x in ("--setenv", k, v)), "--chdir", cwd, "--", *inner]
    return host_run(argv, home=env.get("HOME"), input=stdin, capture_output=True, text=True, timeout=timeout, pass_fds=tuple(pass_fds))  # bwrap itself in host_env


# --- inside the sandbox ---------------------------------------------------------------------------------------------------------------------------
def marked(path: str) -> bool:
    """A folder that is a project of its own, by the names of its marks (PROJECT_MARKS): a stat of each name, nothing in it is opened."""
    return any(os.path.lexists(os.path.join(path, m)) for m in PROJECT_MARKS)


def nested(top: str, keep=()) -> list[str]:
    """The separate projects below `top` (not itself): every folder with a mark (PROJECT_MARKS), outermost only. A folder that is one of `keep`
    (the draft) or leads to one is no other project. Links are not followed; every other folder is looked into, whatever its name or whatever
    `top` says of it (review 40b, finding 3). A folder is known for one by the names of its marks alone: nothing in it is opened before the
    person says so."""
    out = []
    for d, subs, _ in os.walk(top):
        stay = []
        for s in sorted(subs):
            p = os.path.join(d, s)
            if os.path.islink(p) or s in PROJECT_MARKS:  # a repository's own folder is the data of the folder it lies in
                continue
            if any(within(k, [p]) for k in keep):
                if p not in keep:
                    stay.append(s)  # on the way to the draft: what else is in it is looked at too
                continue
            if marked(p):
                out.append(p)
                continue
            stay.append(s)
        subs[:] = stay
    return out


class CopyFailed(Exception):
    """A copy that is not, byte for byte, what was read: it was not taken (review 40b, finding 4). Never an unreadable source: the copy itself."""


def write_all(out: int, data: bytes) -> None:
    """All of `data` to the descriptor, or CopyFailed: os.write may write less than it is given (a filling disk, a signal), and says how much."""
    view = memoryview(data)
    try:
        while view:
            n = os.write(out, view)
            if not 0 < n <= len(view):
                raise CopyFailed(f"a write of {len(view)} bytes took {n}")
            view = view[n:]
    except OSError as e:
        raise CopyFailed(f"the copy could not be written: {e}") from None


def copy_fd(fd: int, out: int, spend=None) -> str:
    """The bytes of `fd`, from where it is, to `out` (a new, empty file opened for reading and writing): the hash of exactly what was written.
    Written all or not at all (write_all), on disk (fsync), and read back from `out` before it counts: a copy that reads back otherwise fails
    (CopyFailed), and no hash of it is returned to authorize anything. An error reading `fd` is an OSError (the source cannot be read).
    `spend(n)`: told of each part before it is written."""
    h = hashlib.sha256()
    while True:
        part = os.read(fd, 1 << 20)
        if not part:
            break
        if spend:
            spend(len(part))
        write_all(out, part)
        h.update(part)
    back, at = hashlib.sha256(), 0
    try:
        os.fsync(out)
        while True:
            part = os.pread(out, 1 << 20, at)
            if not part:
                break
            back.update(part)
            at += len(part)
    except OSError as e:
        raise CopyFailed(f"the copy could not be kept or read back: {e}") from None
    if back.hexdigest() != h.hexdigest():
        raise CopyFailed(f"the copy reads back otherwise than it was written ({at} bytes)")
    return h.hexdigest()


def _copy_file(src: str, to: str, budget: list) -> tuple[str, int]:
    """One regular file, by a descriptor that follows no link and does not wait on a pipe; (its hash, its mode), both of what was read and
    written (copy_fd). What cannot be read is ("", -1); a copy that cannot be made whole raises CopyFailed."""
    fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "", -1

        def spend(n):
            budget[0] -= n
            if budget[0] < 0:
                raise OverflowError(src)
        try:
            out = os.open(to, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as e:
            raise CopyFailed(f"the copy could not be made: {e}") from None
        try:
            sha = copy_fd(fd, out, spend)
        finally:
            os.close(out)
        exe, private = bool(info.st_mode & stat.S_IXUSR), not info.st_mode & (stat.S_IRGRP | stat.S_IROTH)
        mode = (0o755 if exe else 0o644) & (0o700 if private else 0o777)
        try:
            os.chmod(to, mode)
        except OSError as e:
            raise CopyFailed(f"the copy could not be made: {e}") from None
        return sha, mode
    finally:
        os.close(fd)


def copy_root(root: str, into: str, rels=None, budget: int = 32 << 30, hidden=()) -> dict:
    """A snapshot of `root` into `into/content`, and its hash, made of what was copied: {hash, nested, skipped, bytes}. `rels`: only these parts of it
    (a selection, e.g. the packages it uses of the person's own python packages). Every entry is taken once: a file's hash is of the bytes written
    to the copy and read back from it (copy_fd); a copy that is not whole fails all of it (CopyFailed). What is no file, folder or link (a pipe, a
    socket, a device) is not opened. A separate project inside it (one of `hidden`, as the kernel found them before it mounted this sandbox with
    an empty folder over each, or one marked now) is left out as an empty folder and named: it is asked about by its own name."""
    hidden = {os.path.normpath(x) for x in hidden}
    lines, nested_out, skipped, left = [], [], [], [budget]
    to = os.path.join(into, "content")

    def entry(rel: str, src: str, dst: str) -> None:
        try:
            info = os.lstat(src)
        except FileNotFoundError:
            lines.append(f"{rel}\0absent")
            return
        except OSError:
            lines.append(f"{rel}\0unreadable")
            skipped.append(src)
            return
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(src)
            os.symlink(target, dst)
            lines.append(f"{rel}\0link\0{target}")
        elif stat.S_ISDIR(info.st_mode):
            os.mkdir(dst, 0o700)
            if rel != "." and (os.path.normpath(src) in hidden or marked(src)):
                nested_out.append(src)
                lines.append(f"{rel}\0project")
                return
            lines.append(f"{rel}\0dir")
            try:
                names = sorted(os.listdir(src))
            except OSError:
                lines.append(f"{rel}\0unlisted")
                skipped.append(src)
                return
            for n in names:
                entry(n if rel == "." else f"{rel}/{n}", os.path.join(src, n), os.path.join(dst, n))
        elif stat.S_ISREG(info.st_mode):
            try:
                sha, mode = _copy_file(src, dst, left)
            except OSError:
                sha, mode = "", -1
            if mode < 0:
                lines.append(f"{rel}\0unreadable")
                skipped.append(src)
            else:
                lines.append(f"{rel}\0file\0{oct(mode)}\0{sha}")
        else:
            lines.append(f"{rel}\0special")
            skipped.append(src)

    os.makedirs(into, exist_ok=True)
    if rels is None:
        entry(".", root, to)
    else:
        lines.append("selection\0" + "\0".join(sorted(rels)))
        if os.path.isdir(root) and not os.path.islink(root):
            os.mkdir(to, 0o700)
            for rel in sorted(rels):
                os.makedirs(os.path.dirname(os.path.join(to, rel)), exist_ok=True)
                entry(rel, os.path.join(root, rel), os.path.join(to, rel))
        else:
            lines.append(".\0absent")
    h = hashlib.sha256()
    for line in lines:
        h.update(line.encode("utf-8", "surrogateescape") + b"\n")
    for d, subs, _ in os.walk(to, topdown=False) if os.path.isdir(to) and not os.path.islink(to) else ():
        for s in subs:
            if not os.path.islink(os.path.join(d, s)):
                os.chmod(os.path.join(d, s), 0o500)
    if os.path.isdir(to) and not os.path.islink(to):
        os.chmod(to, 0o500)
    return {"hash": h.hexdigest(), "nested": nested_out, "skipped": skipped, "bytes": budget - left[0], "absent": not os.path.lexists(to)}


def git_env(git_dir: str, work_tree: str | None, home: str) -> dict:
    return {"PATH": "/usr/bin:/bin", "HOME": home, "LANG": "C.UTF-8", "GIT_DIR": git_dir, **({"GIT_WORK_TREE": work_tree} if work_tree else {}),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": ":", "GIT_PAGER": "cat",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}


def git_argv(*args: str) -> list[str]:
    """git with nothing of a repository's configuration that runs code (GIT_OFF), for one of the commands that apply no filter (GIT_PLAIN): any
    other is refused here, so that no caller can reach a filter by another command (ValueError)."""
    cmd, rest = args[0], list(args[1:])
    if cmd not in GIT_PLAIN:
        raise ValueError(f"git {cmd} may apply a repository's filters: the kernel does not run it")
    allowed, opts = GIT_PLAIN[cmd], rest[:rest.index("--")] if "--" in rest else rest
    if allowed is not None and any(x.startswith("-") and x not in allowed for x in opts):
        raise ValueError(f"git {cmd} {' '.join(x for x in opts if x.startswith('-'))}: only {', '.join(sorted(allowed))} (no filter is applied)")
    if cmd == "hash-object" and "--no-filters" not in opts:
        raise ValueError("git hash-object runs only with --no-filters")
    return ["/usr/bin/git", *(x for c in GIT_OFF for x in ("-c", c)), cmd, *rest]


def git_mounts(git_dir: str, work_tree: str | None, *, write: bool, parent_rw: str | None = None) -> tuple[list, list, list, list, dict]:
    """(tops, ro, rw, hidden, binds) for git: the work tree (`tops`, read-only, shown as every sandbox shows a folder: capctl.view hides the
    projects below it), the git folder read-only, writable only to write; its info folder is an empty one with only what says which files git
    leaves out."""
    tops, ro, rw, hidden, binds = [work_tree] if work_tree else [], [], [], [], {}
    if parent_rw:  # git init: the folder it is made in
        rw.append(parent_rw)
    else:
        (rw if write else ro).append(git_dir)
        info = os.path.join(git_dir, "info")
        if os.path.islink(info) or os.path.lexists(info) and not os.path.isdir(info):
            raise ValueError(f"{info} is not a folder")
        if write or os.path.isdir(info):  # read-only, a missing one cannot be made
            hidden.append(info)
        for name in ("exclude", "sparse-checkout"):
            if os.path.isfile(os.path.join(info, name)) and not os.path.islink(os.path.join(info, name)):
                binds[os.path.join(info, name)] = os.path.join(info, name)
    return tops, ro, rw, hidden, binds


class GitFailed(Exception):
    pass


class BranchMoved(GitFailed):
    """A publication that is decided not to happen: the branch names neither the head the commit was made on nor the commit (somebody moved it)."""


def _git(*args: str, cwd: str, data: bytes | None = None, ok=(0,), env: dict | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(git_argv(*args), input=data, capture_output=True, cwd=cwd, timeout=600, env={**os.environ, **env} if env else None)
    if r.returncode not in ok:
        raise GitFailed(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()[-600:]}")
    return r


def commit(work_tree: str, message: str, publish: bool = True) -> dict:
    """Inside git's sandbox (GIT_DIR and GIT_WORK_TREE set, the git folder writable): the work tree as it is now made a commit on HEAD, of plumbing
    alone, so that nothing of the repository's runs whatever git's version is (review 40b, finding 5: `git add` selects a clean filter by
    .gitattributes, and GIT_ATTR_SOURCE, which kept it from that, is ignored before git 2.42). The files are those git lists as its own or not
    ignored (ls-files); each is hashed as its bytes are (hash-object --no-filters), a link as where it leads; the trees are made by mktree, the
    commit by commit-tree, the branch moved by update-ref, and the index made the commit's tree by read-tree (no checkout). A folder that is
    a project of its own below the work tree is not in this sandbox: it is not recorded. {commit, made, skipped}.
    The index as it is first (its PREIMAGE, review 42b, finding 10), taken before the work tree is read, after a publication an earlier stop left
    is finished (settle_publication): the index is made the commit's tree only where it is still that preimage (published)."""
    settle_publication(work_tree)
    pre = index_preimage(work_tree)
    made_objects: list[bytes] = []
    wt = work_tree.encode()
    listed = _git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=work_tree).stdout.split(b"\0")
    files, links, skipped = {}, {}, []
    for rel in sorted({x for x in listed if x}):
        p = os.path.join(wt, rel)
        try:
            info = os.lstat(p)
        except FileNotFoundError:
            continue  # gone: not in the commit
        except OSError:
            skipped.append(rel.decode(errors="replace"))
            continue
        if stat.S_ISLNK(info.st_mode):
            links[rel] = os.readlink(p)
        elif stat.S_ISREG(info.st_mode) and b"\n" not in rel and os.access(p, os.R_OK):
            files[rel] = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
        elif not stat.S_ISDIR(info.st_mode):
            skipped.append(rel.decode(errors="replace"))
    entries = {}
    if files:
        def blobs():
            said = _git("hash-object", "-w", "--no-filters", "--stdin-paths", cwd=work_tree, data=b"".join(r + b"\n" for r in files)).stdout.split()
            if len(said) != len(files):
                raise GitFailed("git hash-object: not one hash for each file")
            return said
        said = _whole(blobs, made_objects)
        entries.update({rel: (mode, b"blob", h) for (rel, mode), h in zip(files.items(), said)})
    for rel, target in links.items():
        entries[rel] = (b"120000", b"blob", _whole(lambda t=target: [_git("hash-object", "-w", "--no-filters", "--stdin", cwd=work_tree, data=t).stdout.strip()], made_objects)[0])
    trees: dict[bytes, dict] = {b"": {}}
    for rel, e in entries.items():
        parts = rel.split(b"/")
        for i in range(1, len(parts)):
            trees.setdefault(b"/".join(parts[:i]), {})
        trees[b"/".join(parts[:-1])][parts[-1]] = e
    for d in sorted(trees, key=lambda x: -(x.count(b"/") + 1 if x else 0)):  # the deepest first: a folder's tree names its folders' trees
        listing = b"".join(b"%s %s %s\t%s\0" % (m, t, x, n) for n, (m, t, x) in sorted(trees[d].items()))
        h = _whole(lambda li=listing: [_git("mktree", "-z", cwd=work_tree, data=li).stdout.strip()], made_objects)[0]
        if d:
            up, _, name = d.rpartition(b"/")
            trees[up][name] = (b"040000", b"tree", h)
        else:
            root = h
    head = _git("rev-parse", "-q", "--verify", "HEAD", cwd=work_tree, ok=(0, 1)).stdout.strip()
    was = _git("rev-parse", "-q", "--verify", "HEAD^{tree}", cwd=work_tree, ok=(0, 1)).stdout.strip() if head else b""
    made = was != root
    if made:
        new = _whole(lambda: [_git("commit-tree", root.decode(), *(["-p", head.decode()] if head else []), "-m", message, cwd=work_tree).stdout.strip()], made_objects)[0]
    else:
        new = _whole(lambda: [head], made_objects)[0]
    if not publish:  # staged (review 41b, finding 9): objects only; the branch and the index are as they were until publish()
        # the preimage as an object too (review 43b, finding 7): the ledger entry that takes the version names it, with the commit and the head,
        # so that what publication needs is durable with the decision itself, and recovery reads it from there (publish_recorded)
        pre_blob = _whole(lambda: [_git("hash-object", "-w", "--no-filters", "--stdin", cwd=work_tree, data=json.dumps(pre, sort_keys=True).encode()).stdout.strip()], made_objects)[0]
        harden(made_objects)  # durable before anything names them: the caller's ledger entry (review 43b, finding 6)
        return {"commit": new.decode(), "head": head.decode(), "pre": pre, "pre_blob": pre_blob.decode(), "made": made, "skipped": skipped}
    harden(made_objects)  # before the branch names them
    return {**published(work_tree, new.decode(), head.decode(), pre), "made": made, "skipped": skipped}


# --- GIT OBJECTS, DURABLE BEFORE ANYTHING NAMES THEM (review 43b, finding 6) ----------------------------------------------------------------------
# git writes a loose object without syncing it, or the folder that names it (core.fsync leaves out loose objects by default, and git never syncs a
# folder), and it never writes an object again that it finds already there, whatever that file holds: a power cut that leaves an empty or a
# short object file behind leaves it so for ever (`hash-object -w` of the same bytes sees "there" and writes nothing). So every object a commit of
# the kernel's is made of is, as it is made, read back whole (inflated, its header and its hash checked: _sound) and, where it is not, taken
# away and made once more (_whole); and before the commit is returned to be named (by a ledger entry) or published (by the branch), every one of
# them is synced, with the folders that name them and the repository's frame (harden). A sync that fails fails the commit: nothing names it.
def _loose(gd: str, oid: bytes) -> str:
    x = oid.decode()
    return os.path.join(gd, "objects", x[:2], x[2:])


def _sound(path: str, oid: bytes) -> bool:
    """The loose object at `path` is whole: it inflates to its end, its header says its type and its size, and it hashes to its name (read and
    inflated in parts: nothing large is ever held whole)."""
    h, z, head, size, want, kind = hashlib.new("sha1" if len(oid) == 40 else "sha256"), zlib.decompressobj(), b"", 0, -1, None

    def took(out: bytes) -> bool:
        nonlocal head, size, want, kind
        h.update(out)
        if kind is not None:
            size += len(out)
            return True
        head += out
        if b"\0" not in head:
            return len(head) <= 64
        first, _, rest = head.partition(b"\0")
        kind, _, n = first.partition(b" ")
        want, size = (int(n) if n.isdigit() else -2), len(rest)
        return kind in (b"blob", b"tree", b"commit", b"tag") and want >= 0

    try:
        with open(path, "rb") as f:
            while part := f.read(1 << 20):
                while part:
                    if not took(z.decompress(part, 1 << 22)):
                        return False
                    part = z.unconsumed_tail
        if not took(z.flush()):
            return False
    except (OSError, zlib.error):
        return False
    return kind is not None and z.eof and not z.unused_data and size == want and h.hexdigest().encode() == oid


def _packed(gd: str) -> list[str]:
    pack = os.path.join(gd, "objects", "pack")
    try:
        return sorted(os.path.join(pack, n) for n in os.listdir(pack) if n.endswith((".pack", ".idx")))
    except FileNotFoundError:
        return []


def _whole(make, made: list) -> list[bytes]:
    """`make()` (git writing objects: their names), each object of it then read back whole; one that is not (a loose file a power cut left empty
    or short, which git takes for the object and never writes again) is taken away and `make()` runs once more. GitFailed if it is still not."""
    gd = _git_dir()
    for _ in range(2):
        oids = make()
        bad = [o for o in oids if os.path.lexists(_loose(gd, o)) and not _sound(_loose(gd, o), o)]
        if not bad:
            made.extend(oids)
            return oids
        for o in bad:
            os.unlink(_loose(gd, o))
            _fsync(os.path.dirname(_loose(gd, o)))
    raise GitFailed(f"git object {bad[0].decode()[:12]} cannot be written whole: nothing names it")


def harden(oids) -> None:
    """Before anything names a commit (a ledger entry, the branch): the commit and EVERYTHING IT DEPENDS ON durable (review 46b, finding 5): not
    only the objects the kernel made (`oids`) but its parent read from HEAD, made by the person's git, whose loose objects git leaves unsynced by
    default, and every commit, tree and blob below it. Hardening the objects one by one made a durable commit that named an undurable parent:
    a power cut kept the kernel's commit and its branch and lost the history under it. Walking the history at every build is not affordable; the
    repository's whole store is: _syncfs syncs the file system that holds it (every dirty object file, pack, ref and folder entry on it, whoever
    wrote it), and publication_authority admits only a repository whose objects and refs are all on that one file system (no alternates, no
    mount inside it, no FUSE file system, where syncfs does not reach the storage). An object of `oids` neither loose nor packed is refused.
    OSError / GitFailed: not durable, and the caller names none of them."""
    gd = _git_dir()
    if any(not os.path.lexists(_loose(gd, o)) for o in dict.fromkeys(oids)) and not _packed(gd):
        raise GitFailed("an object of the commit is neither a loose object nor in a pack of this repository: it is not named")
    _syncfs()


# --- PUBLICATION OF A COMMIT: the branch and the index, under git's own index lock, from a protected preimage (review 42b, finding 10) ------------
# A build's commit is made (staged) while the draft lives on: the person may stage a newer edit (git add) before it is published. Publication was
# update-ref (checked against the head it was made on) and read-tree (unconditional): the newer staged edit vanished from the index. Now:
#   - the index's PREIMAGE is taken when the commit is staged (index_preimage: its bytes' hash and its entries), before the work tree is read;
#   - publication holds git's own lock of the index (index.lock, made with O_EXCL semantics as git makes it: a `git add` or `git commit` of the
#     person meanwhile waits for it or fails, and none of theirs is lost) from reading the index to putting the new one in place, and the
#     repository's publication authority (capctl-publish.lock, flock on a descriptor the kernel opened on the host: one kernel publisher at a time
#     across every view and every kernel root, and an index.lock of the kernel's found while holding it is a stopped one's; review 44b, finding 3);
#   - the new index is the commit's tree WHERE THE INDEX IS STILL ITS PREIMAGE, and what was staged since then, path by path, where it is not
#     (next_index); it is computed before anything is changed, so a failure there changes nothing;
#   - a journal (capctl-publish.json, durable before the branch moves) says what is being published; a stop anywhere after it is finished by the
#     next git operation of the kernel on that draft (settle_publication: at every staged commit, every publication and every build): the branch
#     moved if it was not (it still names the head the commit was made on), then the index made as above from the preimage the journal keeps.
#     A stop before it changed nothing. So a stop between update-ref and the index leaves neither the branch's commit with the old index, nor a
#     lost staged edit, nor a lock of the kernel's held for ever.
PUBLISH_LOCK, PUBLISH_JOURNAL, INDEX_MARK = "capctl-publish.lock", "capctl-publish.json", b"capctl-publish "


def _git_dir() -> str:
    return os.environ["GIT_DIR"]


def _fsync(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _entries(index: str | None, work_tree: str) -> bytes:
    """`ls-files --stage -z` of an index file (None: none: no entries)."""
    if index is None:
        return b""
    return _git("ls-files", "--stage", "-z", cwd=work_tree, env={"GIT_INDEX_FILE": index}).stdout


def _by_path(entries: bytes) -> dict[bytes, tuple]:
    out: dict[bytes, list] = {}
    for rec in entries.split(b"\0"):
        if rec:
            out.setdefault(rec.split(b"\t", 1)[1], []).append(rec)
    return {k: tuple(sorted(v)) for k, v in out.items()}


def _scratch(gd: str, data: bytes | None = None) -> str:
    """A file of the kernel's in the git folder (its name says whose): a copy of an index to read, or one to write."""
    path = os.path.join(gd, f"capctl-index-{os.getpid()}-{os.urandom(4).hex()}")
    if data is not None:
        with open(path, "wb") as f:
            f.write(data)
    return path


def index_preimage(work_tree: str) -> dict:
    """The index as it is: {sha: its bytes' sha256 ("" where there is none), entries: its entries (ls-files --stage -z), base64}. Read from a copy,
    so the entries are those of the bytes the hash is of."""
    gd = _git_dir()
    try:
        with open(os.path.join(gd, "index"), "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return {"sha": "", "entries": ""}
    copy = _scratch(gd, data)
    try:
        return {"sha": hashlib.sha256(data).hexdigest(), "entries": base64.b64encode(_entries(copy, work_tree)).decode()}
    finally:
        for x in (copy, copy + ".lock"):
            try:
                os.unlink(x)
            except FileNotFoundError:
                pass


# THE PUBLICATION AUTHORITY (review 44b, finding 3): one lock per repository, held by the host's own file system, shared by every kernel process
# and every sandbox that publishes to it, whatever view it sees the repository through. A flock taken on a file as a sandbox's view serves it is
# local to that view (viewfs serves no lock to the host, nor to another view): two builds in two views each held "the" lock, and one took the
# other's live index.lock for a stopped one's. So the lock is never opened by its name inside a sandbox. The kernel opens it on the host, outside
# every view (publication_authority: the git folder's own capctl-publish.lock, reached from / one name at a time, no link followed: the repository
# is its key, so every kernel root and every view that publishes to it meets the same lock), and hands the sandbox that descriptor (inherited,
# its number in AUTHORITY_ENV); _PublishLock takes flock on that descriptor alone, after checking that it is the lock file the sandbox sees in its
# git folder. No authority, no publication, no settlement: an index.lock of the kernel's is never taken over without it.
AUTHORITY_ENV = "CAPCTL_PUBLISH_AUTHORITY"
FUSE_SUPER_MAGIC = 0x65735546
_libc = None


def _c():
    global _libc
    if _libc is None:
        import ctypes
        _libc = ctypes.CDLL(None, use_errno=True)
    return _libc


def _fs_type(fd: int) -> int:
    import ctypes
    buf = ctypes.create_string_buffer(512)
    if _c().fstatfs(fd, buf) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return int.from_bytes(buf.raw[:ctypes.sizeof(ctypes.c_long)], sys.byteorder, signed=True)


def _authority_fd() -> int:
    try:
        fd = int(os.environ[AUTHORITY_ENV])
        os.fstat(fd)
        return fd
    except (KeyError, ValueError, OSError):
        raise GitFailed("no publication authority was given (the kernel opens it on the host): nothing is made durable, nothing is decided") from None


def _syncfs() -> None:
    """THE REPOSITORY'S STORE DURABLE, WHOLE (review 46b, findings 4 and 5): syncfs(2) on the file system of the publication authority (a file of
    the repository's git folder the kernel opened on the host, outside every view: the real file system, which a sync through the view does not
    reach). Everything written there before it, whoever wrote it, which inode and which folder entry, is on stable storage when it returns: every
    object of the history (the person's unsynced parent commit included), packs, HEAD, loose refs, packed-refs, a reftable, and every folder entry
    that names them. A write-back error on that file system since the authority was opened fails it (OSError): nothing is decided."""
    import ctypes
    if _c().syncfs(_authority_fd()) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"the repository's file system cannot be synced: {os.strerror(e)}")


MOUNTINFO = "/proc/self/mountinfo"


def _mount_points() -> list[str]:
    """Every mount point of this process's mount namespace (the host's, where the authority is opened and the views are served from), from the
    kernel's own mount table, its escapes decoded. OSError where the table cannot be read."""
    with open(MOUNTINFO, "rb") as f:
        lines = f.read().splitlines()
    out = []
    for line in lines:
        fields = line.split(b" ")
        if len(fields) > 4:
            out.append(os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), fields[4])))
    return out


def _one_store(gd: str, fd: int) -> None:
    """On the host: the repository's whole store (objects, packs, refs, HEAD, packed-refs, a reftable: everything in its git folder) is on the
    file system of the authority `fd`, so that _syncfs makes it durable. Decided from the mount table (review 47b, finding 3), not by walking:
    a walk sees what it looks at (a folder's device) and misses what it does not (a single object file or pack bind-mounted from another file
    system); the mount table lists every mount, a file's included. Refused (OSError: nothing is published there):
      - any mount point inside the git folder (the git folder itself may be one: everything in it is then on that mount, the authority too);
      - objects kept by another repository (objects/info/alternates, http-alternates);
      - a FUSE file system (syncfs does not reach a FUSE server's storage);
      - a SYMBOLIC LINK anywhere in the store (review 48b, finding 1): objects/ and everything in it (its fan-out folders, the objects, pack/,
        info/), refs/ and everything in it, HEAD, packed-refs, a reftable. git makes none there (only the long-deprecated core.preferSymlinkRefs
        made HEAD one, which the ref reads, O_NOFOLLOW, already refuse); one leads wherever it points (another file system, another folder),
        which a device read with lstat (the link's own) never shows, and syncfs of this one never reaches;
    and, a second line, any folder of objects/ or refs/, any pack, HEAD or packed-refs whose device is not the authority's."""
    if _fs_type(fd) == FUSE_SUPER_MAGIC:
        raise OSError(errno.EXDEV, f"on a FUSE file system, its storage cannot be synced from here, nothing is published there: {gd}")
    try:
        points = _mount_points()
    except OSError as e:
        raise OSError(errno.EXDEV, f"the mount table cannot be read ({e.strerror}): {gd}'s store cannot be shown to be one file system") from None
    inside = sorted(p for p in points if p != gd and within(p, [gd]))
    if inside:
        raise OSError(errno.EXDEV, f"mounted inside the repository (from another file system, or another place of it), what it holds is not made "
                      f"durable with the repository, nothing is published there: {inside[0]} in {gd}")
    dev = os.fstat(fd).st_dev
    for alt in ("alternates", "http-alternates"):
        try:
            said = read_nofollow(os.path.join(gd, "objects", "info", alt))
        except FileNotFoundError:
            continue
        if any(x.strip() and not x.strip().startswith(b"#") for x in said.splitlines()):
            raise OSError(errno.EXDEV, f"keeps objects in another repository (objects/info/{alt}), their durability is not this repository's: {gd}")
    _no_links(gd)
    paths = [gd, *(os.path.join(gd, x) for x in ("HEAD", "packed-refs", "objects", "reftable"))]
    objects = os.path.join(gd, "objects")
    if os.path.isdir(objects) and not os.path.islink(objects):
        paths += [os.path.join(objects, n) for n in os.listdir(objects)]
        pack = os.path.join(objects, "pack")
        if os.path.isdir(pack) and not os.path.islink(pack):
            paths += [os.path.join(pack, n) for n in os.listdir(pack)]
    refs = os.path.join(gd, "refs")
    for here, subs, _ in os.walk(refs):
        paths += [here]
    for p in paths:
        try:
            if os.lstat(p).st_dev != dev:
                raise OSError(errno.EXDEV, f"on another file system than the repository, it cannot be made durable with it, nothing is published there: {p} in {gd}")
        except FileNotFoundError:
            continue


STORE = ("HEAD", "packed-refs", "objects", "refs", "reftable")  # what the git folder keeps the history and the branch in


def _no_links(gd: str) -> None:
    """No symbolic link anywhere in the store (STORE, walked whole, no link followed: os.scandir's own entry types). OSError (EXDEV) at the first."""
    def refuse(p):
        raise OSError(errno.EXDEV, "a symbolic link in the repository's store (git never makes one), what it leads to is not made durable with the "
                      f"repository, nothing is published there: {p} in {gd}")
    stack = []
    for name in STORE:
        p = os.path.join(gd, name)
        if os.path.islink(p):
            refuse(p)
        if os.path.isdir(p):
            stack.append(p)
    while stack:
        with os.scandir(stack.pop()) as entries:
            for e in entries:
                if e.is_symlink():
                    refuse(e.path)
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)


def publication_authority(git_dir: str) -> int:
    """On the host, outside every view: the descriptor of the repository's publication lock (`<git folder>/capctl-publish.lock`, made if it is
    not there), not locked (whoever publishes locks it: _PublishLock). OSError where it cannot be opened as a plain file of that folder, or the
    repository is not all on its file system (_one_store)."""
    fd = open_nofollow(os.path.join(os.path.realpath(git_dir), PUBLISH_LOCK), os.O_RDONLY | os.O_CREAT | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, f"{git_dir}/{PUBLISH_LOCK} is not a file")
        _one_store(os.path.realpath(git_dir), fd)  # what _syncfs on this descriptor makes durable is the whole repository (review 46b, finding 5)
        return fd
    except BaseException:
        os.close(fd)
        raise


class _PublishLock:
    """The repository's publication authority held (flock on the descriptor the host opened: publication_authority; freed by a stop, once the
    host that ran the sandbox closes its own copy). GitFailed where there is none, or it is not this repository's lock file."""

    def __init__(self, gd: str):
        self.path = os.path.join(gd, PUBLISH_LOCK)

    def _same(self) -> bool:
        try:
            here = os.lstat(self.path)
        except FileNotFoundError:
            return False
        return stat.S_ISREG(here.st_mode) and here.st_ino == os.fstat(self.fd).st_ino

    def __enter__(self):
        try:
            self.fd = int(os.environ[AUTHORITY_ENV])
            os.fstat(self.fd)
        except (KeyError, ValueError, OSError):
            raise GitFailed("no publication authority was given (the kernel opens it on the host): nothing was published, no lock was taken over") from None
        if not self._same():
            raise GitFailed(f"the publication authority given is not {self.path}: nothing was published, no lock was taken over")
        end = time.monotonic() + 120
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise GitFailed("another build of this draft is publishing its commit: nothing was published") from None
                time.sleep(0.05)
        if not self._same():  # replaced while it was waited for: what is held is no longer the repository's lock
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            raise GitFailed(f"{self.path} was replaced while it was waited for: nothing was published, no lock was taken over")
        _HELD[0] += 1
        return self

    def __exit__(self, *exc):
        _HELD[0] -= 1
        fcntl.flock(self.fd, fcntl.LOCK_UN)


_HELD = [0]  # the publication authority is held by this process (_PublishLock): a kernel-marked lock found is a stopped one's


def _index_lock(gd: str) -> str:
    """git's own lock of the index, taken as git takes it (made only where there is none: a link of a whole file of the kernel's to index.lock,
    so that it is never seen empty) and marked as the kernel's. Held by the repository's publication authority only (_PublishLock, held by every
    caller): one of the kernel's found here is a stopped one's, and is taken over; one of git's (the person's `git add`) is waited for, then refused."""
    lock = os.path.join(gd, "index.lock")
    mine = _scratch(gd, INDEX_MARK + f"{os.getpid()} {time.time()}\n".encode())
    try:
        _fsync(mine)  # its mark durable before its name can be (the journal syncs the git folder while it is held): a power cut never leaves an
        # empty index.lock, which would be taken for the person's git and refuse every later publication
        end = time.monotonic() + 20
        while True:
            try:
                os.link(mine, lock)
                return lock
            except FileExistsError:
                if _kernels(lock):
                    os.unlink(lock)  # a stopped publication's (the publication lock is held here): taken over
                    continue
                if time.monotonic() > end:
                    raise GitFailed("the draft's index is locked by another git command (index.lock): nothing was published") from None
                time.sleep(0.1)
    finally:
        os.unlink(mine)


def _kernels(lock: str) -> bool:
    """`lock` is a plain file the kernel marked (read without following a link, without waiting on a pipe)."""
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode) and os.pread(fd, len(INDEX_MARK), 0) == INDEX_MARK
    finally:
        os.close(fd)


def _unlock(lock: str) -> None:
    if _kernels(lock):
        os.unlink(lock)


def _head(work_tree: str) -> str:
    return _git("rev-parse", "-q", "--verify", "HEAD", cwd=work_tree, ok=(0, 1)).stdout.strip().decode()


def next_index(work_tree: str, commit: str, pre: dict | None) -> str:
    """The index publication puts in place (a file of the kernel's in the git folder, written and synced; read with the index lock held): the
    commit's tree, and, at every path where the index is no longer its preimage, the index as it is now (what was staged since: kept). Without a
    preimage (a caller that has none) the index is taken to have been the tree of the commit's parent."""
    gd = _git_dir()
    index = os.path.join(gd, "index")
    try:
        with open(index, "rb") as f:
            now = f.read()
    except FileNotFoundError:
        now = None
    out = _scratch(gd)
    try:
        _git("read-tree", commit, cwd=work_tree, env={"GIT_INDEX_FILE": out})
        if pre is None:
            parent = _git("rev-parse", "-q", "--verify", f"{commit}^", cwd=work_tree, ok=(0, 1)).stdout.strip().decode()
            base = _scratch(gd)
            try:
                if parent:
                    _git("read-tree", parent, cwd=work_tree, env={"GIT_INDEX_FILE": base})
                pre = {"sha": None, "entries": base64.b64encode(_entries(base if parent else None, work_tree)).decode()}
            finally:
                for x in (base, base + ".lock"):
                    try:
                        os.unlink(x)
                    except FileNotFoundError:
                        pass
        if now is None or hashlib.sha256(now).hexdigest() != pre.get("sha"):
            copy = _scratch(gd, now) if now is not None else None
            try:
                was, is_ = _by_path(base64.b64decode(pre.get("entries") or "")), _by_path(_entries(copy, work_tree))
            finally:
                for x in ((copy, copy + ".lock") if copy else ()):
                    try:
                        os.unlink(x)
                    except FileNotFoundError:
                        pass
            staged = sorted(p for p in {*was, *is_} if was.get(p) != is_.get(p))
            if staged:
                zero = b"0" * len(commit)
                info = b"".join(b"0 " + zero + b"\t" + p + b"\0" + b"".join(e + b"\0" for e in is_.get(p, ())) for p in staged)
                _git("update-index", "-z", "--index-info", cwd=work_tree, data=info, env={"GIT_INDEX_FILE": out})
        _fsync(out)
        return out
    except BaseException:
        for x in (out, out + ".lock"):
            try:
                os.unlink(x)
            except FileNotFoundError:
                pass
        raise


# THE BRANCH, READ FOR A DECISION, IS DURABLE FIRST (review 45b, finding 4; review 46b, finding 4). git writes a ref (update-ref: <ref>.lock
# renamed over the ref; pack-refs: packed-refs.lock renamed over packed-refs; a detached HEAD: HEAD.lock renamed over HEAD) without syncing the
# file or the folder that names it. A ref that names a value is not yet one a power cut keeps. Syncing the files that hold it one by one and
# comparing the value before and after was not enough: the person's git could replace packed-refs (or a detached HEAD, away and back) with a
# new, unsynced file holding the same value between the sync and the second read; the value matched, the storage that held it was never synced.
# So nothing is decided from the branch (published, already published, moved elsewhere: the journal removed, an outcome recorded) unless
# _decided_head read it, the one authority over it. Every place the value is kept is ONE inventory (_inventory: HEAD and the whole chain of
# symbolic refs git follows, to its limit, the terminal loose ref, packed-refs, a reftable, and every folder that names them; review 47b,
# finding 2: a chain followed one hop left its terminal ref unlocked and unsnapshotted), and the locks (_RefLocks: git's own <name>.lock of
# each, O_EXCL as git makes them; no git can replace any of them while held), the snapshot (_ref_snapshot: inode, ctime and size of each) and
# the syncs all take it. The long whole-file-system flush happens before the locks; under them only the inventory is synced (and the file
# system again only where the branch moved since the flush). Contention (a git holding one of the locks) is waited for, then a retryable
# failure; a sync that fails decides nothing: the journal and the obligation stay.
REF_LOCK_WAIT = 20
SYMREF_DEPTH = 5  # git's own limit of symbolic refs followed (refs.h SYMREF_MAXDEPTH)


class _Busy(Exception):
    pass


def _read_ref(gd: str, rel: str) -> bytes | None:
    """The bytes of the loose ref file `rel` (HEAD included), not following a link (a symlink HEAD of an old git is refused); None where there is
    none (a packed ref, or an unborn one)."""
    try:
        fd = os.open(os.path.join(gd, rel), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise GitFailed(f"{rel} is not a ref file ({e.strerror}): nothing is decided") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise GitFailed(f"{rel} is not a ref file: nothing is decided")
        return _read_fd(fd).strip()
    finally:
        os.close(fd)


def _inventory(gd: str) -> dict:
    """EVERY PLACE THE BRANCH'S VALUE IS KEPT (review 47b, finding 2), resolved the way git resolves it: HEAD and every symbolic ref after it,
    to git's own limit (HEAD -> refs/heads/alias -> refs/heads/sub/main: each of them a file), the terminal ref (a loose file, or packed),
    packed-refs, a reftable. {chain: the names followed, files: each file that holds or leads to the value, folders: every folder that names
    one of them, up to the git folder, locks: git's lock file of each}. One inventory, used by the locks (_RefLocks), the snapshot
    (_ref_snapshot) and the syncs (_decided_head) alike: none of them can cover a place another left out. GitFailed: a chain git would not follow
    (outside refs/, a loop, deeper than git's limit), so nothing is decided."""
    if _read_ref(gd, "HEAD") is None:
        raise GitFailed("the git folder has no HEAD: nothing is decided")
    chain = ["HEAD"]
    while True:
        said = _read_ref(gd, chain[-1])
        if said is None or not said.startswith(b"ref: "):
            break
        name = said[5:].decode(errors="surrogateescape")
        ref = os.path.normpath(os.path.join(gd, name))
        if not within(ref, [os.path.join(gd, "refs")]) or ref == os.path.join(gd, "refs"):
            raise GitFailed(f"{chain[-1]} names {name!r}, not a ref of this git folder: nothing is decided")
        name = os.path.relpath(ref, gd)
        if name in chain:
            raise GitFailed(f"the symbolic refs {' -> '.join(chain)} -> {name} loop: nothing is decided")
        if len(chain) > SYMREF_DEPTH:
            raise GitFailed(f"the symbolic refs {' -> '.join(chain)} go deeper than git follows: nothing is decided")
        chain.append(name)
    files, folders = list(chain), {"."}
    for name in chain[1:]:
        up = os.path.dirname(name)
        while up and up != ".":
            folders.add(up)
            up = os.path.dirname(up)
    locks = [n + ".lock" for n in chain]
    if chain[-1] != "HEAD":  # a branch: packed-refs may hold it
        files.append("packed-refs")
        locks.append("packed-refs.lock")
    table = os.path.join(gd, "reftable")
    if os.path.isdir(table):
        folders.add("reftable")
        files += [os.path.join("reftable", n) for n in sorted(os.listdir(table)) if not n.endswith(".lock")]
        locks.append(os.path.join("reftable", "tables.list.lock"))
    return {"chain": chain, "files": files, "folders": sorted(folders, key=lambda x: (-x.count("/"), x)), "locks": locks}


class _RefLocks:
    """git's own locks of every place of the inventory (_inventory), held (made as git makes them: a link of a whole marked file of the kernel's,
    O_EXCL; marked, so that one a stop left is known as the kernel's), and released in the end, each only where it is still the one this made.
    Under the locks the chain is resolved again and must be the same (else _Busy: taken again). Only under the publication authority: a
    kernel-marked lock found is a stopped one's and is taken over; any other is git's (_Busy). `inv`: the inventory the locks cover.

    Ownership (review 49b, finding 1): every lock this makes is a link of ONE file, the marked scratch file, so it is this one's exactly where
    its inode is that file's (`own`: (device, inode), read once from the open file before any lock is made; the inode stays this file's while
    any lock still links it). Each lock is registered (`taken`) BEFORE its link is made: whatever fails after the link (a read of it, anything
    later) leaves no lock of this one's untracked. Release tries every registered lock, each on its own (one that fails does not stop the
    others), takes failures again a few times (a transient error clears), and keeps those it still could not remove: marked, they are the
    stopped kernel's locks the next settlement removes (kernel_locks, _settle_held); the release says so (GitFailed)."""

    RELEASE_TRIES = (0.0, 0.05, 0.25)  # pauses before each pass over the locks still registered

    def __init__(self, gd: str):
        self.gd, self.taken, self.inv, self.own = gd, [], None, None

    def __enter__(self):
        gd = self.gd
        if not _HELD[0]:
            raise GitFailed("the branch is read for a decision only under the publication authority: nothing is decided")
        inv = _inventory(gd)
        mine = os.path.join(gd, f"capctl-index-{os.getpid()}-{os.urandom(4).hex()}")
        fd = os.open(mine, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        try:  # ONE cleanup scope from the scratch file to the revalidation under the locks (reviews 48b finding 3, 49b finding 1): anything that
            # fails in it (a lock held by git, a read of a lock, a ref that cannot be read, a chain that changed) releases every lock this made
            try:
                st = os.fstat(fd)
                self.own = (st.st_dev, st.st_ino)
                try:
                    write_all(fd, INDEX_MARK + f"{os.getpid()} {time.time()} refs\n".encode())
                except CopyFailed as e:
                    raise GitFailed(f"the ref lock marker could not be written whole: {e}; nothing is decided") from e
                os.fsync(fd)  # never seen (nor left by a power cut) empty: an empty lock would be taken for git's and refuse every later decision
                for rel in inv["locks"]:
                    lock = os.path.join(gd, rel)
                    os.makedirs(os.path.dirname(lock), exist_ok=True)  # as git makes a packed ref's folders to lock it
                    while True:
                        self.taken.append(lock)  # registered before it can exist: a failure right after the link still finds it
                        try:
                            os.link(mine, lock)
                            break
                        except FileExistsError:
                            self.taken.pop()  # not made by this one
                            if _kernels(lock):
                                os.unlink(lock)  # a stopped kernel's (the authority is held here: no live one's)
                                continue
                            raise _Busy(rel) from None
            finally:
                os.close(fd)
                try:
                    os.unlink(mine)
                except FileNotFoundError:
                    pass
            again = _inventory(gd)
            if again["chain"] != inv["chain"] or again["locks"] != inv["locks"]:  # the chain changed before its locks were all held: taken again
                raise _Busy(" -> ".join(inv["chain"]))
            self.inv = again
            return self
        except BaseException as e:
            left = self._release()
            if left:
                e.add_note(left)
            raise

    def _release(self) -> str:
        """Every registered lock still this one's removed; each tried on its own, failures tried again (RELEASE_TRIES). "" when none is left,
        else what is left and why (they stay registered and marked: the next settlement removes them)."""
        errors = {}
        for pause in self.RELEASE_TRIES:
            if not self.taken:
                break
            time.sleep(pause)
            errors, still = {}, []
            for lock in reversed(self.taken):
                try:
                    st = os.lstat(lock)
                    if (st.st_dev, st.st_ino) == self.own:
                        os.unlink(lock)
                except FileNotFoundError:
                    pass
                except OSError as err:
                    errors[lock] = err.strerror or str(err)
                    still.append(lock)
            self.taken = still[::-1]
        if not self.taken:
            return ""
        return ("locks of the kernel's could not be removed (" + "; ".join(f"{os.path.relpath(x, self.gd)}: {errors.get(x, '?')}" for x in self.taken)
                + "): marked as the kernel's, the next settlement of the publication removes them")

    def __exit__(self, kind, value, tb):
        left = self._release()
        if left:
            if value is not None:
                value.add_note(left)
            else:
                raise GitFailed(left)


def _ref_snapshot(gd: str, inv: dict) -> tuple:
    """The inventory's places as they are: the chain, and each file and folder (the git folder itself aside: other entries of it come and go)
    as (path, inode, ctime, size), or (path, None) where there is none."""
    out = [tuple(inv["chain"])]
    for rel in [*inv["files"], *(x for x in inv["folders"] if x != ".")]:
        try:
            i = os.lstat(os.path.join(gd, rel))
            out.append((rel, i.st_ino, i.st_ctime_ns, i.st_size))
        except FileNotFoundError:
            out.append((rel, None))
    return tuple(out)


def _decided_head(work_tree: str) -> str:
    """HEAD as a decision may read it (review 45b finding 4; 46b finding 4; 47b finding 2): the value and every place that keeps it durable as
    read, under git's locks of the whole inventory:
      1. the value read, then the repository's file system synced whole (_syncfs), WITHOUT the locks: the long flush (everything another
         program has written meanwhile) is never made while the person's git is kept out; the objects the value names were written before it
         was read, so they are durable now;
      2. under the locks (_RefLocks: the chain resolved again, the same): snapshot and value; where the value is not the one read before the
         flush (the branch moved meanwhile: what it names now may be newer than the flush), the file system synced whole again, under the locks;
      3. every file and folder of the inventory synced (fsync: the storage that holds the value, whichever inode it is now);
      4. snapshot and value again, both unchanged.
    Contention is waited for, then a retryable failure. GitFailed / OSError where it cannot be: nothing is decided from it, the journal and the
    obligation stay."""
    gd = _git_dir()
    end = time.monotonic() + REF_LOCK_WAIT
    busy = "?"
    while True:
        flushed = _head(work_tree)
        _syncfs()
        try:
            with _RefLocks(gd) as locks:
                inv = locks.inv
                before, seen = _ref_snapshot(gd, inv), _head(work_tree)
                if seen != flushed:
                    _syncfs()
                for rel in [*inv["files"], *inv["folders"]]:
                    if os.path.lexists(os.path.join(gd, rel)):
                        _fsync(os.path.join(gd, rel))
                after, now = _ref_snapshot(gd, inv), _head(work_tree)
                if before == after and seen == now:
                    return now
                busy = "the branch's storage changed under git's locks (a writer that does not take them)"
        except _Busy as e:
            busy = f"{e} is locked by another git command"
        if time.monotonic() > end:
            raise GitFailed(f"the branch cannot be read durable ({busy}): nothing is decided, the publication stays owed")
        time.sleep(0.05)


def kernel_locks(gd: str) -> list[str]:
    """Locks of the kernel's a stop left in the git folder (marked: index.lock, HEAD.lock, packed-refs.lock, a reftable's, any ref's): each keeps
    the person's git out until a settlement under the publication authority removes it (_settle_held). Read on the host too (capctl)."""
    out = [os.path.join(gd, x) for x in ("index.lock", "HEAD.lock", "packed-refs.lock", os.path.join("reftable", "tables.list.lock"))]
    for here, _, names in os.walk(os.path.join(gd, "refs")):
        out += [os.path.join(here, n) for n in names if n.endswith(".lock")]
    return [x for x in out if _kernels(x)]


def _classified(work_tree: str, head: str, new: str, why: str = "") -> None:
    """With the branch read durable (_decided_head): nothing where it names `new` (the publication may go on); where it still names `head`, the
    commit it was made on, a RETRYABLE failure (a ref lock another git holds meanwhile, review 45b, finding 5: the journal and the obligation stay,
    the next settlement tries again); only where it names neither has the branch moved: the journal removed, BranchMoved (decided for good)."""
    now = _decided_head(work_tree)
    if now == new:
        return
    if now == head:
        raise GitFailed(f"the branch still names {head[:12] or 'nothing'}, and {new[:12]} could not be made its commit yet ({why or 'not moved'}): "
                        "the publication stays owed and the next git operation of the kernel tries again")
    _journal(_git_dir(), None)
    raise BranchMoved(f"the branch moved meanwhile (to {now[:12] or 'nothing'}): it stays there, and the index as it is; {new[:12]} is not published"
                      + (f" ({why})" if why else ""))


def _journal(gd: str, j: dict | None) -> None:
    path = os.path.join(gd, PUBLISH_JOURNAL)
    if j is None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
    else:
        tmp = _scratch(gd, json.dumps(j).encode())
        _fsync(tmp)
        os.replace(tmp, path)
    _fsync(gd)


def _between(step: str) -> None:
    """A point of a publication where a test stops it (it replaces this); nothing here."""


def _publish(work_tree: str, j: dict, resumed: bool = False) -> dict:
    """With the publication lock held: the branch moved to j["commit"] from j["head"] and the index made next_index, under git's index lock, the
    journal durable before the branch moves and gone once both are. A branch that names neither (moved meanwhile by somebody else) is left as
    it is, and so is the index: nothing is published (BranchMoved). A branch that still names the head after update-ref failed (another git holds
    the ref's lock a moment) is no movement: GitFailed, the journal kept, tried again (review 45b, finding 5). The branch that names the commit is
    made durable (_decided_head) whether this run moved it or an earlier one did, before the index, the journal's removal or any answer (review
    45b, finding 4): every caller (a publication, its recovery, a recorded build's publication) goes through here."""
    gd, new, head = _git_dir(), j["commit"], j["head"]
    lock = _index_lock(gd)
    out = None
    try:
        now = _head(work_tree)
        if now not in (head, new):  # moved elsewhere: decided (the journal removed, BranchMoved) only from a durable branch
            _classified(work_tree, head, new)
            now = new
        out = next_index(work_tree, new, j.get("pre"))  # before anything changes: a failure here changes nothing
        if not resumed:
            _journal(gd, j)
        failed = ""
        if now != new:
            try:
                _git("update-ref", "HEAD", new, *([head] if head else []), cwd=work_tree)
            except GitFailed as e:  # moved meanwhile (a branch command takes no index lock), or its ref lock held a moment: told apart below
                failed = str(e)
        _classified(work_tree, head, new, failed)  # the confirmed branch durable, or retryable, or moved: nothing past here otherwise
        _between("moved")
        os.replace(out, os.path.join(gd, "index"))
        out = None
        _fsync(gd)
        _between("indexed")
    finally:
        if out:
            for x in (out, out + ".lock"):
                try:
                    os.unlink(x)
                except FileNotFoundError:
                    pass
        _unlock(lock)
    _journal(gd, None)
    return {"commit": new}


class Unsettled(GitFailed):
    """A publication a stop left could not be finished (its branch, or its index, is not what the journal says yet): nothing after it is decided,
    and the journal stays for the next try (review 44b, finding 7)."""


def settle_publication(work_tree: str) -> dict | None:
    """A publication a stop left (its journal), finished; an index lock of the kernel's a stop left, removed. What was resumed, or None.
    Unsettled where it cannot be finished."""
    gd = _git_dir()
    if not (os.path.exists(os.path.join(gd, PUBLISH_JOURNAL)) or kernel_locks(gd)):
        return None
    with _PublishLock(gd):
        return _settle_held(work_tree)


def _settle_held(work_tree: str) -> dict | None:
    """With the publication authority held: a publication a stop left, finished (both its branch and its index: _publish), or decided not to
    happen (the branch moved elsewhere meanwhile: BranchMoved, its journal gone). Anything else that keeps it from being finished RAISES
    (Unsettled): every caller (a commit staged, a publication, a recorded build's publication, a settlement) stops there with nothing decided,
    so that no caller reads a branch that names the commit as its publication done while its index is not (review 44b, finding 7)."""
    gd = _git_dir()
    for lock in kernel_locks(gd):  # a stopped kernel's git locks (the authority is held: no live one's): the person's git is kept out no longer
        if lock != os.path.join(gd, "index.lock"):
            _unlock(lock)
    try:
        with open(os.path.join(gd, PUBLISH_JOURNAL), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        _unlock(os.path.join(gd, "index.lock"))  # stopped before its journal: nothing else of it was changed (the authority is held: no live one's)
        return None
    try:
        j = json.loads(raw)
        return {**_publish(work_tree, j, resumed=True), "resumed": True}
    except BranchMoved as e:
        return {"commit": j.get("commit"), "resumed": False, "unpublished": str(e)}
    except (GitFailed, OSError, ValueError) as e:
        raise Unsettled(f"a publication a stop left could not be finished, and nothing after it is decided: {e}") from None


def publish_recorded(work_tree: str, commit: str, head: str, pre: dict | None = None, pre_blob: str | None = None) -> dict:
    """THE PUBLICATION OF A RECORDED BUILD (review 43b, finding 7), the first time and at every recovery alike: what the ledger entry of a version
    names (its commit, the head it was made on, its index preimage as an object: pre_blob) made the branch's and the index's, or decided not to be.
    {commit, state: "published" | "unpublished", reason}. Under the publication lock, after a publication a stop left is finished:
      - the branch names the commit, or a commit whose history holds it: published (somebody went on from it); the index is not touched again;
      - it names the head the commit was made on: published now (_publish: journal, branch, index from the preimage);
      - it names anything else: unpublished, for good (BranchMoved).
    GitFailed for anything else (a lock held by the person's git, a git that fails, a publication a stop left that cannot be finished: Unsettled):
    nothing is decided, and the caller's record stays pending. Only once the settlement finished both the branch and the index is a branch that
    names the commit read as its publication (review 44b, finding 7)."""
    gd = _git_dir()
    with _PublishLock(gd):
        _settle_held(work_tree)  # raises where it cannot finish: nothing below is read
        now = _head(work_tree)
        if now != head:  # published already, or moved elsewhere: an outcome is recorded from this, so it is read durable (review 45b, finding 4)
            now = _decided_head(work_tree)
        if now and now != head and (now == commit or _git("merge-base", "--is-ancestor", commit, now, cwd=work_tree, ok=(0, 1)).returncode == 0):
            return {"commit": commit, "state": "published", "already": True}
        if now != head:
            return {"commit": commit, "state": "unpublished", "reason": f"the branch moved meanwhile (to {now[:12] or 'nothing'}); {commit[:12]} is not in its history"}
        if pre is None and pre_blob:
            pre = json.loads(_git("cat-file", "blob", pre_blob, cwd=work_tree).stdout)
        try:
            _publish(work_tree, {"commit": commit, "head": head, "pre": pre})
        except BranchMoved as e:
            return {"commit": commit, "state": "unpublished", "reason": str(e)}
        return {"commit": commit, "state": "published"}


def published(work_tree: str, new: str, head: str, pre: dict | None = None) -> dict:
    """A staged commit made the branch's (moved only from `head`, the commit it was made on: a branch moved meanwhile stays where it is) and the
    index its tree where the index is still `pre`, its preimage when the commit was staged (what was staged since is kept)."""
    with _PublishLock(_git_dir()):
        _settle_held(work_tree)
        return _publish(work_tree, {"commit": new, "head": head, "pre": pre})
