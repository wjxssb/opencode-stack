"""Bounded metadata-only observations of launch documents in one leased private workspace."""
import ctypes
import os
import pwd
import stat
import struct
import tempfile
import threading
import time

CLOSE_WRITE = 0x00000008
MOVED_TO = 0x00000080
DIRECTORY_LOST = 0x00000400 | 0x00000800
LOST = DIRECTORY_LOST | 0x00002000 | 0x00004000 | 0x00008000
EVENT = struct.Struct("iIII")
OBSERVE_SECONDS = 5
REPEAT_SECONDS = 120


def below(path, parent):
    return path != parent and os.path.commonpath([path, parent]) == parent


def private_directory(path, temp):
    """Resolve each component from the trusted temporary root without traversing a symlink."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    current = os.open(temp, flags)
    try:
        for part in os.path.relpath(path, temp).split(os.sep):
            following = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = following
        return current
    except BaseException:
        os.close(current)
        raise


def file_stamp(directory, name):
    """Never follow a link or open a document for reading."""
    try:
        s = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_nlink != 1:
        return None
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)


class Documents:
    """The caller already holds the GUI workspace lease. No directory listings or recursive watches."""
    @classmethod
    def open(cls, cwd, command):
        if not cwd or not command:
            return None
        path = os.path.abspath(cwd)
        temp = os.path.realpath(tempfile.gettempdir())
        homes = {os.path.abspath(os.path.expanduser("~")), pwd.getpwuid(os.getuid()).pw_dir}
        if not below(path, temp) or any(path == home or below(path, home) for home in homes):
            return None
        if ".." in os.fsdecode(cwd).split(os.sep):
            return None
        try:
            directory = private_directory(path, temp)
        except OSError:
            return None
        keep = False
        try:
            obj = cls(path, directory, temp)
            if not obj.private():
                return None
            for arg in command[1:]:
                if not isinstance(arg, str) or not arg or arg.startswith("-"):
                    continue
                # Only a literal direct child passed to the GUI as a launch argument.
                name = os.path.basename(arg)
                if arg not in (name, "./" + name, os.path.join(path, name)) or not name:
                    continue
                if file_stamp(directory, name) is not None:
                    obj.names.add(os.fsencode(name))
            if not 1 <= len(obj.names) <= 8:
                return None
            keep = True
            return obj
        finally:
            if not keep:
                os.close(directory)

    def __init__(self, path, directory, temp):
        self.path = path
        self.temp = temp
        self.directory = directory
        self.names = set()

    def private(self):
        try:
            pinned = os.fstat(self.directory)
            current = private_directory(self.path, self.temp)
            try:
                return (os.path.samestat(pinned, os.fstat(current)) and stat.S_ISDIR(pinned.st_mode)
                        and pinned.st_uid == os.getuid() and pinned.st_mode & 0o077 == 0)
            finally:
                os.close(current)
        except OSError:
            return False

    def stamps(self):
        if self.private():
            return {name: file_stamp(self.directory, name) for name in self.names}
        return {}

    def close(self):
        os.close(self.directory)


class Observation:
    """One release. Kernel events and changed regular-file metadata must agree to report an effect."""
    def __init__(self, docs, control_valid=None):
        self.docs = docs
        self.control_valid = control_valid
        self.fd = -1
        self.lock = threading.RLock()
        self.done = threading.Event()
        self.started = time.monotonic()
        self.release = None
        self.status = {"status": "UNKNOWN", "content_verified": False, "window_open": False}
        if docs is None or not docs.private():
            return
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if self.fd < 0 or libc.inotify_add_watch(self.fd, os.fsencode(f"/proc/self/fd/{docs.directory}"),
                                                     CLOSE_WRITE | MOVED_TO | DIRECTORY_LOST) < 0:
                self.close()
                return
            self.before = docs.stamps()
            self.status["scope"] = "opened_document_in_leased_private_workspace"
        except (AttributeError, OSError):
            self.close()

    def events(self):
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return {}
        # A saturated queue cannot establish a complete interval.
        if len(data) == 65536:
            raise OSError("event batch limit")
        changes = {}
        offset = 0
        while offset < len(data):
            _, mask, _, size = EVENT.unpack_from(data, offset)
            offset += EVENT.size
            name = data[offset:offset + size].split(b"\0", 1)[0]
            offset += size
            if mask & LOST:
                raise OSError("observation lost")
            if name in self.docs.names:
                changes[name] = changes.get(name, 0) | mask
        return changes

    def before_release(self):
        self.release = self.last_poll = time.monotonic()
        self.status["release_started_ms"] = self.ms(self.release)
        if self.fd < 0:
            return
        try:
            prior = self.events()
            stamps = self.docs.stamps()
            # A link or permission change before release invalidates the original authority.
            self.baseline = {name: stamp for name, stamp in stamps.items() if stamp and self.before.get(name) == stamp}
            if not self.baseline:
                self.close()
                return
            self.status.update(window_open=True, observed_before_release=bool(prior))
        except OSError:
            self.close()

    def ms(self, at):
        return round((at - self.started) * 1000)

    def poll(self):
        with self.lock:
            if self.fd < 0 or self.release is None:
                return
            now = time.monotonic()
            if self.control_valid and not self.control_valid():
                self.close(uncertain=True)
                return
            if now - self.release > OBSERVE_SECONDS or not self.docs.private():
                self.close()
                return
            try:
                changes = self.events()
                stamps = self.docs.stamps()
                for name, mask in changes.items():
                    before, after = self.baseline.get(name), stamps.get(name)
                    if not before or not after or before == after:
                        continue
                    if mask & (CLOSE_WRITE | MOVED_TO):
                        self.status.update(status="REPLACEMENT_OBSERVED" if before[:2] != after[:2] else "WRITE_OBSERVED",
                            event="moved_to" if mask & MOVED_TO else "close_write",
                            observed_between_ms=[self.ms(self.last_poll), self.ms(now)])
                        self.close()
                        return
                self.last_poll = now
            except OSError:
                self.close()

    def await_late(self):
        if self.fd < 0:
            return
        def observe():
            while not self.done.wait(.05):
                self.poll()
        threading.Thread(target=observe, daemon=True, name="leased-document-observation").start()

    def receipt(self):
        self.poll()
        with self.lock:
            return dict(self.status)

    def close(self, uncertain=False):
        with self.lock:
            self.done.set()
            if self.fd >= 0:
                os.close(self.fd)
                self.fd = -1
            if uncertain:
                self.status = {"status": "UNKNOWN", "content_verified": False, "reason": "input_or_release_unconfirmed"}
            self.status["window_open"] = False
