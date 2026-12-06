"""No-follow, directory-fd anchored file operations for tools/install.py (Linux, stdlib only).

The installer writes into a target tree (normally the home directory) that other processes of the same user can change
while it runs. A path based call resolves every component again each time, so a directory that was checked and then
swapped for a symlink, or renamed away, redirects the write to wherever the new path leads. Here nothing is resolved
by path below the target root:

* The root is opened once. Every component below it is opened with openat(O_DIRECTORY|O_NOFOLLOW) relative to the fd
  of its parent, so a symlink (or anything that is not a directory) where a directory is needed is refused with
  UnsafePath, never followed.
* The (st_dev, st_ino) of each directory is pinned the first time it is reached; reaching the same relative path again
  and finding another inode raises TreeChanged.
* check() validates the pinned chain before and after transactions. Namespace mutations are sent to a small
  Landlock-constrained syscall worker, so a moved-out directory descriptor cannot redirect those mutations.
* New file data and metadata are prepared in O_TMPFILE anonymous inodes, then published atomically without replacing
  existing entries. Existing file metadata changes use replacement with a preserved preimage instead of fchmod.
* Directory metadata uses exact-descriptor preimages and restores mode, atime and mtime when the chain changes.
  Concurrent rename itself changes ctime; this is recovery of persistent state, not serializable isolation from a
  malicious same-uid actor. Unsupported kernel/filesystem protections fail closed.
"""
import array, collections, ctypes, errno, json, os, resource, signal, socket, stat, subprocess, sys

O_PATH = getattr(os, 'O_PATH', 0o10000000)
O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
O_DIR_SEARCH = O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC   # a directory we may search but not read
O_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC      # NONBLOCK: never hang on a planted FIFO
O_CREATE = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
RENAME_NOREPLACE = 1
NAME_MAX = 255


class UnsafePath(Exception):
    """A path that must not be used: invalid syntax, or a symlink / non-directory where a directory is needed."""


class TreeChanged(Exception):
    """Another process changed the target tree while the installer was working in it."""


def split(rel):
    """'a/b/c' -> ('a', 'b', 'c'); refuses absolute paths, '.', '..', empty components and NUL bytes."""
    if not isinstance(rel, str) or not rel or '\0' in rel or rel.startswith('/'):
        raise UnsafePath(f'invalid path {rel!r}')
    parts = tuple(rel.split('/'))
    if any(p in ('', '.', '..') or len(os.fsencode(p)) > NAME_MAX for p in parts):
        raise UnsafePath(f'invalid path {rel!r}')
    return parts


def ident(st):
    return (st.st_dev, st.st_ino)


def join(parts):
    return '/'.join(parts) or '.'


_libc = ctypes.CDLL(None, use_errno=True)
_renameat2 = getattr(_libc, 'renameat2', None)
if _renameat2 is not None:
    _renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    _renameat2.restype = ctypes.c_int
_syncfs = getattr(_libc, 'syncfs', None)
_syscall = _libc.syscall
_syscall.restype = ctypes.c_long
_linkat = _libc.linkat
_linkat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
_linkat.restype = ctypes.c_int
SYS_OPENAT2 = 437                    # the same number on every architecture (Linux 5.6 and later)
RESOLVE_NO_MAGICLINKS, RESOLVE_NO_SYMLINKS, RESOLVE_BENEATH = 0x02, 0x04, 0x08
OPENAT2 = {'available': None}        # None until first use, then True/False


class _OpenHow(ctypes.Structure):
    _fields_ = [('flags', ctypes.c_uint64), ('mode', ctypes.c_uint64), ('resolve', ctypes.c_uint64)]


def openat2_beneath(dir_fd, path, flags, mode):
    """openat2(dir_fd, path, RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS|RESOLVE_NO_MAGICLINKS): the kernel resolves the
    whole relative path in one step, refusing any symlink and anything that would leave dir_fd. Returns None when
    the kernel (or a seccomp filter) does not offer openat2."""
    if OPENAT2['available'] is False:
        return None
    how = _OpenHow(flags, mode, RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)
    fd = _syscall(ctypes.c_long(SYS_OPENAT2), ctypes.c_int(dir_fd), ctypes.c_char_p(os.fsencode(path)),
                  ctypes.byref(how), ctypes.c_size_t(ctypes.sizeof(how)))
    if fd < 0:
        e = ctypes.get_errno()
        if e in (errno.ENOSYS, errno.EPERM) and OPENAT2['available'] is None and not _openat2_works(dir_fd):
            OPENAT2['available'] = False  # no openat2 in this kernel, or a seccomp filter refuses it
            return None
        raise OSError(e, os.strerror(e), path)
    OPENAT2['available'] = True
    return fd


def _openat2_works(dir_fd):
    """Does openat2 itself work here? (EPERM can also be a real answer for one file, e.g. an immutable directory.)"""
    how = _OpenHow(O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, 0, RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)
    fd = _syscall(ctypes.c_long(SYS_OPENAT2), ctypes.c_int(dir_fd), ctypes.c_char_p(b'.'), ctypes.byref(how),
                  ctypes.c_size_t(ctypes.sizeof(how)))
    if fd < 0:
        return False
    os.close(fd)
    return True


def rename_noreplace(src_dir_fd, src, dst_dir_fd, dst):
    """renameat2(..., RENAME_NOREPLACE): raises FileExistsError instead of replacing an existing entry."""
    if _renameat2 is None:
        raise OSError(errno.ENOSYS, 'renameat2 is required (glibc 2.28 or later)')
    if _renameat2(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), RENAME_NOREPLACE) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e), src, None, dst)


def syncfs(fd):
    if _syncfs is not None and _syncfs(fd) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def _namespace_worker(channel, root_fd, parent):
    """One short-lived syscall worker of this Tree, not an installation manager. Landlock checks the actual
    destination ancestry inside the kernel even when the caller's directory fd was moved after its check.
    No metadata or arbitrary execution operation exists on this channel."""
    try:
        if _libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
            os._exit(126)
        own_root = os.open(f'/proc/self/fd/{root_fd}', O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        # Do not inherit the install lock's open-file description or any write-capable source/user descriptor.
        keep = sorted({channel.fileno(), own_root})
        previous = 3
        for fd in keep:
            os.closerange(previous, fd)
            previous = fd + 1
        os.closerange(previous, 2147483647)
        _libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE: an unrelated same-uid process cannot steal staging fds
        abi = _syscall(ctypes.c_long(444), None, 0, 1)
        if abi < 2:
            raise OSError(errno.ENOSYS, 'Landlock ABI 2 is required for safe namespace mutations')
        rights = sum(1 << b for b in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13))
        if abi >= 3:
            rights |= 1 << 14
        attr = ctypes.c_uint64(rights)
        rules = _syscall(ctypes.c_long(444), ctypes.byref(attr), ctypes.sizeof(attr), 0)
        if rules < 0:
            raise OSError(ctypes.get_errno(), 'landlock_create_ruleset')
        raw = (rights.to_bytes(8, 'little') + own_root.to_bytes(4, 'little', signed=True))
        rule = ctypes.create_string_buffer(raw, 12)
        if (_syscall(ctypes.c_long(445), ctypes.c_int(rules), 1, ctypes.byref(rule), 0) < 0
                or _libc.prctl(38, 1, 0, 0, 0) != 0
                or _syscall(ctypes.c_long(446), ctypes.c_int(rules), 0) < 0):
            raise OSError(ctypes.get_errno(), 'Landlock namespace restriction')
        os.close(rules)
        channel.send(json.dumps({'ready': True, 'landlock_abi': abi}).encode())
    except BaseException as e:
        try:
            channel.send(json.dumps({'ready': False, 'error': str(e)}).encode())
        finally:
            os._exit(126)
    while True:
        data, ancillary, flags, _ = channel.recvmsg(65536, socket.CMSG_SPACE(16 * array.array('i').itemsize))
        if not data:
            os._exit(0)
        fds = []
        try:
            for level, kind, value in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    handles = array.array('i')
                    handles.frombytes(value[:len(value) - len(value) % handles.itemsize])
                    fds.extend(handles)
            if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                raise OSError(errno.E2BIG, 'truncated namespace request')
            op, args = json.loads(data)
            if op == 'mkdir':
                os.mkdir(args[0], args[1], dir_fd=fds[0])
            elif op == 'symlink':
                os.symlink(args[0], args[1], dir_fd=fds[0])
            elif op == 'link':
                os.link(args[0], args[1], src_dir_fd=fds[0], dst_dir_fd=fds[1], follow_symlinks=False)
            elif op == 'publish':
                # O_TMPFILE needs proc/self/fd + AT_SYMLINK_FOLLOW for unprivileged publication.
                source = os.fsencode(f'/proc/self/fd/{fds[0]}')
                if _linkat(-100, source, fds[1], os.fsencode(args[0]), 0x400) != 0:
                    raise OSError(ctypes.get_errno(), 'publish anonymous file')
            elif op == 'rename':
                if _renameat2(fds[0], os.fsencode(args[0]), fds[1], os.fsencode(args[1]), args[2]) != 0:
                    raise OSError(ctypes.get_errno(), 'renameat2')
            elif op == 'unlink':
                os.unlink(args[0], dir_fd=fds[0])
            elif op == 'rmdir':
                os.rmdir(args[0], dir_fd=fds[0])
            else:
                raise OSError(errno.EINVAL, 'unsupported namespace operation')
            channel.send(b'{"ok":true}')
        except OSError as e:
            channel.send(json.dumps({'ok': False, 'errno': e.errno, 'error': str(e)}).encode())
        finally:
            for fd in fds:
                os.close(fd)


def set_meta(fd, mode=None, mtime_ns=None, atime_ns=None):
    """chmod / set atime=mtime through an fd of the inode itself. An O_PATH fd (a directory we cannot read) cannot do
    fchmod; its /proc/self/fd magic link still names exactly that inode, never a path that could have been swapped."""
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        if mtime_ns is not None:
            os.utime(fd, ns=(mtime_ns if atime_ns is None else atime_ns, mtime_ns))
    except OSError as e:
        if e.errno != errno.EBADF:
            raise
        via = f'/proc/self/fd/{fd}'
        if mode is not None:
            os.chmod(via, mode)
        if mtime_ns is not None:
            os.utime(via, ns=(mtime_ns if atime_ns is None else atime_ns, mtime_ns))


def write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


class Tree:
    """A target tree anchored at one directory fd. Paths are tuples of components relative to the root.

    Directory fds are cached (least recently used are closed) and must not be closed by callers."""

    def __init__(self, root, create=False, cache=None):
        root = os.path.abspath(root)
        # The root and every ancestor must satisfy the same no-follow policy as its descendants. In particular,
        # never call realpath/makedirs before this walk: a symlink there used to redirect the entire installation.
        fd = os.open('/', O_DIR)
        try:
            for name in root.split('/')[1:]:
                if not name:
                    continue
                try:
                    child = os.open(name, O_DIR, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(name, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(name, O_DIR, dir_fd=fd)
                os.close(fd)
                fd = child
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise UnsafePath(f'target root {root} contains a symlink or non-directory; refusing to follow it') from None
            raise
        self.root = root
        self.root_fd = fd
        self._channel = None
        self._worker = None
        self._anonymous = {}
        self._ids = {(): ident(os.fstat(self.root_fd))}
        self._fds = collections.OrderedDict()
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        self._cap = cache or max(64, min(1024, (soft if soft > 0 else 1024) // 4))

    def _mutate(self, op, args, fds):
        if self._channel is None:
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            # Exec a fresh stdlib worker. Forking the loaded million-entry snapshot retained its manifest
            # heap and reserved gigabytes of virtual memory, causing avoidable ENOMEM under concurrency.
            try:
                process = subprocess.Popen([sys.executable, '-I', '-B', os.path.abspath(__file__),
                                            '--namespace-worker', str(child.fileno()), str(self.root_fd),
                                            str(os.getpid())], pass_fds=(child.fileno(), self.root_fd),
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            except BaseException:
                parent.close()
                child.close()
                raise
            child.close()
            self._channel, self._worker = parent, process
            ready = json.loads(parent.recv(65536))
            if not ready.get('ready'):
                raise UnsafePath('kernel namespace guard unavailable: ' + ready.get('error', 'worker failed'))
        handles = array.array('i', fds)
        self._channel.sendmsg([json.dumps([op, args]).encode()], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, handles)])
        raw = self._channel.recv(65536)
        if not raw:
            raise UnsafePath('kernel namespace guard exited; refusing mutation')
        result = json.loads(raw)
        if not result.get('ok'):
            if result['errno'] in (errno.EACCES, errno.EXDEV):
                raise TreeChanged('kernel denied namespace mutation outside the authorized target: ' + result['error'])
            raise OSError(result['errno'], result['error'])

    def guarded_meta(self, parts, fd, mode=None, mtime_ns=None):
        """Check exact inode and chain on both sides; restore the preimage if an inode is moved meanwhile.
        Existing regular files are never changed here: they are copied and atomically published instead."""
        before = os.fstat(fd)
        def check():
            self.check(parts if stat.S_ISDIR(before.st_mode) else parts[:-1])
            now = self.lstat(parts)
            if now is None or ident(now) != ident(before):
                raise TreeChanged(f'{join(parts)} changed during metadata update')
        check()
        try:
            set_meta(fd, mode, mtime_ns)
            check()
        except BaseException:
            # This exact descriptor is our preimage. Never resolve a potentially replaced path for recovery.
            set_meta(fd, stat.S_IMODE(before.st_mode), before.st_mtime_ns, before.st_atime_ns)
            raise

    def close(self):
        for fd in self._anonymous.values():
            os.close(fd)
        self._anonymous.clear()
        if self._channel is not None:
            self._channel.close()
            self._channel = None
            self._worker.wait()
            self._worker = None
        for fd in self._fds.values():
            os.close(fd)
        self._fds.clear()
        if self.root_fd is not None:
            os.close(self.root_fd)
            self.root_fd = None

    # ------------------------------------------------------------ directories
    def _open_dir(self, pfd, name, parts):
        try:
            fd = os.open(name, O_DIR, dir_fd=pfd)
        except PermissionError:
            fd = os.open(name, O_DIR_SEARCH, dir_fd=pfd)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise UnsafePath(f'{join(parts)} is a symlink or not a directory; refusing to follow it') from None
            raise
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            os.close(fd)
            raise UnsafePath(f'{join(parts)} is not a directory')
        want = self._ids.get(parts)
        if want is not None and want != ident(st):
            os.close(fd)
            raise TreeChanged(f'{join(parts)} was replaced by another directory while the installer was using it')
        self._ids[parts] = ident(st)
        self._fds[parts] = fd
        while len(self._fds) > self._cap:
            os.close(self._fds.popitem(last=False)[1])
        return fd

    def dir(self, parts, create=False, mode=0o777, on_create=None):
        """fd of the directory at `parts`. Missing components are created (mkdirat, `mode` before umask) when
        `create`; on_create(parts) runs before each mkdir so a journal can announce it."""
        if not parts:
            return self.root_fd
        fd = self._fds.get(parts)
        if fd is not None:
            self._fds.move_to_end(parts)
            return fd
        i = len(parts) - 1
        while i > 0 and parts[:i] not in self._fds:
            i -= 1
        for j in range(i, len(parts)):
            sub = parts[:j + 1]
            # always fetch the parent from the cache: check() below may have closed and reopened it
            pfd = self.root_fd if j == 0 else self._cached(parts[:j])
            try:
                self._open_dir(pfd, parts[j], sub)
                continue
            except FileNotFoundError:
                if not create:
                    raise
            self.check(parts[:j])
            pfd = self.dir(parts[:j])
            if on_create:
                on_create(sub)
            try:
                self._mutate('mkdir', [parts[j], mode], [pfd])
                made = True
            except FileExistsError:
                made = False  # made by someone else in between: _open_dir still refuses anything but a directory
            except FileNotFoundError:
                raise TreeChanged(f'{join(parts[:j])} was removed while the installer was writing below it') from None
            try:
                self._open_dir(pfd, parts[j], sub)
            except FileNotFoundError:
                raise TreeChanged(f'{join(sub)} was removed right after it was made') from None
            try:
                self.check(sub)
            except TreeChanged:
                if made:  # the parent left the tree between check and mkdir: take back what was made there
                    try:
                        st = os.stat(parts[j], dir_fd=pfd, follow_symlinks=False)
                        if ident(st) == self._ids.get(sub):
                            self._mutate('rmdir', [parts[j]], [pfd])
                    except OSError:
                        pass
                self.forget(sub)
                raise
        return self._cached(parts)

    def _cached(self, parts):
        fd = self._fds.get(parts)
        return self.dir(parts) if fd is None else fd

    def reset(self):
        """Forget every pinned directory (the root stays): the next walk sees the tree as it is now."""
        for fd in self._fds.values():
            os.close(fd)
        self._fds.clear()
        self._ids = {(): self._ids[()]}

    def pinned(self, parts):
        return self._ids.get(parts)

    def forget(self, parts, subtree=True):
        """Drop cached fds and pinned identities at `parts`, and below it unless `subtree` is False (for an entry
        that has nothing pinned below it: a file, a link, a directory just removed while empty)."""
        if not subtree:
            fd = self._fds.pop(parts, None)
            if fd is not None:
                os.close(fd)
            self._ids.pop(parts, None)
            return
        n = len(parts)
        for p in [p for p in self._fds if p[:n] == parts]:
            os.close(self._fds.pop(p))
        for p in [p for p in self._ids if p and p[:n] == parts]:
            del self._ids[p]

    def check(self, parts):
        """Raise TreeChanged unless root -> ... -> parts is still the chain of directories pinned earlier."""
        # stat(root) follows a replacement symlink pointing at the moved original inode, hiding a root swap.
        base = os.open('/', O_DIR)
        try:
            fd = openat2_beneath(base, self.root.lstrip('/') or '.', O_DIR, 0)
            if fd is None:
                raise UnsafePath('openat2 is unavailable; refusing an installation without kernel path confinement')
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
        except OSError as e:
            if e.errno not in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR, errno.EXDEV, errno.EAGAIN):
                raise
            st = None
        finally:
            os.close(base)
        if st is None or ident(st) != self._ids[()]:
            raise TreeChanged(f'the target root {self.root} was moved or replaced')
        pfd = self.root_fd
        for j in range(len(parts)):
            sub = parts[:j + 1]
            try:
                st = os.stat(parts[j], dir_fd=pfd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is None or ident(st) != self._ids.get(sub):
                raise TreeChanged(f'{join(sub)} was moved or replaced while the installer was writing below it')
            try:
                pfd = self.dir(sub)
            except FileNotFoundError:
                raise TreeChanged(f'{join(sub)} was removed while the installer was writing below it') from None

    # ------------------------------------------------------------ entries
    def lstat(self, parts):
        """Stat without following the last component; None when it (or a parent directory) does not exist."""
        try:
            pfd = self.dir(parts[:-1])
            return os.stat(parts[-1], dir_fd=pfd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def open_read(self, parts):
        """(fd, stat) of an existing regular file, opened without following a symlink."""
        pfd = self.dir(parts[:-1])
        try:
            fd = os.open(parts[-1], O_READ, dir_fd=pfd)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise UnsafePath(f'{join(parts)} is a symlink; refusing to follow it') from None
            raise
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise UnsafePath(f'{join(parts)} is not a regular file')
        return fd, st

    def open_path(self, parts):
        """O_PATH fd of an existing entry (never following a symlink) to change mode/times of exactly that inode."""
        pfd = self.dir(parts[:-1])
        return os.open(parts[-1], O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=pfd)

    def create(self, dparts, name, mode=0o600):
        """Allocate an unnamed inode beneath the checked root. Its bytes and metadata remain private until
        rename_noreplace publishes the completed file atomically. Unsupported filesystems fail closed."""
        self.dir(dparts)
        self.check(dparts)
        if self.lstat(dparts + (name,)) is not None or (dparts, name) in self._anonymous:
            raise FileExistsError(errno.EEXIST, 'temporary name already exists', name)
        if _libc.prctl(4, 0, 0, 0, 0) != 0:
            raise UnsafePath('cannot protect anonymous staging descriptors')
        fd = openat2_beneath(self.root_fd, join(dparts), os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, mode)
        if fd is None:
            raise UnsafePath('openat2 is unavailable; refusing a write without kernel path confinement')
        try:
            self.check(dparts)
            self._anonymous[dparts, name] = os.dup(fd)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _unlink_fresh(self, dparts, name, want):
        """Remove `name` (only while it is the inode `want`) from whatever directory is at `dparts` now, reached by
        a fresh no-follow walk from the root that does not use or change the pinned identities."""
        fds = [self.root_fd]
        try:
            for part in dparts:
                fds.append(os.open(part, O_DIR, dir_fd=fds[-1]))
            st = os.stat(name, dir_fd=fds[-1], follow_symlinks=False)
            if ident(st) == want:
                self._mutate('unlink', [name], [fds[-1]])
        except OSError:
            pass
        finally:
            for fd in fds[1:]:
                os.close(fd)

    def rename_noreplace(self, dparts, old, new, new_dparts=None):
        pfd = self.dir(dparts)
        qfd = pfd if new_dparts is None else self.dir(new_dparts)
        anonymous = self._anonymous.get((dparts, old))
        if anonymous is not None:
            self._mutate('publish', [new], [anonymous, qfd])
            os.close(self._anonymous.pop((dparts, old)))
        else:
            self._mutate('rename', [old, new, RENAME_NOREPLACE], [pfd, qfd])

    def replace(self, dparts, old, new):
        """Atomic replace for the installer's own state files (never a user entry)."""
        pfd = self.dir(dparts)
        if (dparts, old) in self._anonymous:
            self.rename_noreplace(dparts, old, old)
        self._mutate('rename', [old, new, 0], [pfd, pfd])

    def unlink(self, dparts, name):
        anonymous = self._anonymous.pop((dparts, name), None)
        if anonymous is not None:
            os.close(anonymous)
            return
        self._mutate('unlink', [name], [self.dir(dparts)])

    def unlink_if(self, dparts, name, want):
        """Remove `name` only while it is still the inode `want` (dev, ino); True when removed."""
        anonymous = self._anonymous.get((dparts, name))
        if anonymous is not None:
            if ident(os.fstat(anonymous)) != want:
                return False
            os.close(self._anonymous.pop((dparts, name)))
            return True
        try:
            pfd = self.dir(dparts)
            st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if ident(st) != want:
            return False
        self._mutate('unlink', [name], [pfd])
        return True

    def rmdir(self, dparts, name):
        self._mutate('rmdir', [name], [self.dir(dparts)])
        self.forget(dparts + (name,), subtree=False)  # it was empty: nothing below it can still be pinned

    def mkdir(self, dparts, name, mode):
        self._mutate('mkdir', [name, mode], [self.dir(dparts)])

    def symlink(self, target, parts):
        self._mutate('symlink', [target, parts[-1]], [self.dir(parts[:-1])])

    def readlink(self, parts):
        return os.readlink(parts[-1], dir_fd=self.dir(parts[:-1]))

    def link(self, src, dst):
        """Hard link `dst` to the inode at `src`; a symlink at `src` is linked as itself, never followed."""
        self._mutate('link', [src[-1], dst[-1]], [self.dir(src[:-1]), self.dir(dst[:-1])])

    def utime_nofollow(self, parts, mtime_ns):
        fd = self.open_path(parts)
        before = os.fstat(fd)
        class Timespec(ctypes.Structure):
            _fields_ = [('sec', ctypes.c_long), ('nsec', ctypes.c_long)]
        def apply(atime, mtime):
            values = (Timespec * 2)(Timespec(*divmod(atime, 1_000_000_000)),
                                         Timespec(*divmod(mtime, 1_000_000_000)))
            if _libc.utimensat(fd, b'', values, 0x1100) != 0:  # AT_EMPTY_PATH | AT_SYMLINK_NOFOLLOW
                raise OSError(ctypes.get_errno(), 'utimensat exact symlink descriptor')
        try:
            self.check(parts[:-1])
            apply(mtime_ns, mtime_ns)
            try:
                self.check(parts[:-1])
                if ident(self.lstat(parts)) != ident(before):
                    raise TreeChanged('symlink replaced during metadata transaction')
            except BaseException:
                apply(before.st_atime_ns, before.st_mtime_ns)
                raise
        finally:
            os.close(fd)

    def listdir(self, parts):
        return os.listdir(self.dir(parts))


if __name__ == '__main__':
    if len(sys.argv) != 5 or sys.argv[1] != '--namespace-worker':
        raise SystemExit('internal namespace worker only')
    _namespace_worker(socket.socket(fileno=int(sys.argv[2])), int(sys.argv[3]), int(sys.argv[4]))
