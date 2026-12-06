"""What a file or media item a session had was, by content: where its bytes are, their sha256, size, type, and the pixels or
seconds when they are cheap to know. Capture states it once, when a record is first written (sources.opencode._media_refs);
recall returns it so a later session can find the exact file and tell whether the one at that path is still it.

Three ways to know an item, each named in ``from``:
- ``inline``: the session held the bytes themselves (base64 in the message). Their hash is what the session had, exactly.
- ``archive``: core's media archive holds the original under its sha256 (media-archive.ts writes each file once, after
  checking that hash). The name is the hash, so nothing is read again; only the header is, for its pixels or seconds.
- ``file``: a local path, looked at by capture. Its hash is the file as capture found it, ``observed_at``; when the file was
  modified after the event (``modified_after_event``), it is not the version the session saw, and says so.

Costs are bounded. A file is hashed once per (device, inode, size, mtime): a later cycle that meets it again hits the cache.
An archive file is never hashed. Headers are read up to HEADER_BYTES. ffprobe (CPU only; it opens no device) runs for audio
and video only, once per file version, with a timeout. Nothing here writes anywhere, and any failure costs that field, never
the capture.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import threading
import time

SHA256 = re.compile(r"[a-f0-9]{64}")
ARCHIVE_NAME = re.compile(r"([a-f0-9]{64})\.[a-z0-9]{1,8}")
HANDLE = re.compile(r"media:([a-f0-9]{12,64})")
HEADER_BYTES = 256 * 1024
# Host labels of paths on this host (sources.opencode.archive_host_for): none outside SSH views, the controller inside one.
LOCAL_HOSTS = (None, "controller")
# A file this large is not hashed in a capture cycle (about half a second of one core at 2 GB/s): its size and mtime are kept.
HASH_LIMIT = 1024 * 1024 * 1024
PROBE_SECONDS = 10
CACHE_ENTRIES = 8192
# The fields a recalled media entry may carry from an identity (retrieval). ``file`` is the absolute path of the bytes.
FIELDS = ("file", "sha256", "bytes", "mime", "width", "height", "duration_s", "from", "mtime", "observed_at",
          "modified_after_event", "not_hashed", "in_archive")


# ---------------------------------------------------------------- headers
def image_size(head: bytes):
    """(width, height) from the first bytes of a PNG, GIF, JPEG, WebP or BMP, else None. Reads no more than it is given."""
    try:
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            return struct.unpack(">II", head[16:24])
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", head[6:10])
        if head[:2] == b"BM" and len(head) >= 26:
            width, height = struct.unpack("<ii", head[18:26])
            return width, abs(height)
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            kind = head[12:16]
            if kind == b"VP8X":
                return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
            if kind == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
                width, height = struct.unpack("<HH", head[26:30])
                return width & 0x3FFF, height & 0x3FFF
            if kind == b"VP8L" and head[20:21] == b"\x2f":
                bits = int.from_bytes(head[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            return None
        if head[:2] == b"\xff\xd8":
            at = 2
            while at + 9 <= len(head):
                if head[at] != 0xFF:
                    return None
                marker = head[at + 1]
                if marker == 0xFF:
                    at += 1
                    continue
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    at += 2
                    continue
                length = struct.unpack(">H", head[at + 2:at + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    height, width = struct.unpack(">HH", head[at + 5:at + 9])
                    return width, height
                at += 2 + length
    except (struct.error, IndexError, ValueError):
        return None
    return None


def wav_duration(head: bytes):
    """Seconds of a PCM WAV from its header (fmt byte rate, data size), else None."""
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    at, rate = 12, None
    try:
        while at + 8 <= len(head):
            kind, size = head[at:at + 4], struct.unpack("<I", head[at + 4:at + 8])[0]
            if kind == b"fmt ":
                rate = struct.unpack("<I", head[at + 16:at + 20])[0]
            elif kind == b"data":
                return round(size / rate, 3) if rate else None
            at += 8 + size + (size & 1)
    except struct.error:
        return None
    return None


def _shape(mime, head):
    """What a header says by itself: pixels of an image, seconds of a WAV."""
    mime = (mime or "").lower()
    if mime.startswith("image/"):
        size = image_size(head)
        if size and size[0] > 0 and size[1] > 0:
            return {"width": int(size[0]), "height": int(size[1])}
    if mime.startswith("audio/") or head[:4] == b"RIFF":
        seconds = wav_duration(head)
        if seconds is not None:
            return {"duration_s": seconds}
    return {}


def _timed_media(mime):
    mime = (mime or "").lower()
    return mime.startswith("audio/") or mime.startswith("video/")


# ---------------------------------------------------------------- identity
class Identifier:
    """One capture process's identity source: an archive directory (core's, absolute) and whether local paths are this host's.

    ``local``: paths the session named are files of this host (capture runs beside the server whose archive it was handed);
    None decides it from the archive (Identifier.local). Off, only inline bytes and the archive's names are believed; a path
    is recorded as it was named and nothing more."""

    def __init__(self, archive=None, *, local=None, hash_limit=HASH_LIMIT, ffprobe=None, clock=None):
        self._archive_arg = archive
        self._local = local
        self.hash_limit = hash_limit
        self.ffprobe = shutil.which("ffprobe") if ffprobe is None else (ffprobe or None)
        # Lowest CPU priority by nice(1): a preexec_fn is not safe in a process with threads.
        self.nice = [shutil.which("nice"), "-n", "19"] if shutil.which("nice") else []
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._files = OrderedDict()     # (dev, ino, size, mtime_ns) -> facts
        self._archived = OrderedDict()  # archive name -> facts
        self._names, self._stamp = [], None
        self._resolved, self._asked = None, None
        self.counts = {"hashed": 0, "hashed_bytes": 0, "probed": 0, "cache_hits": 0}

    @property
    def local(self):
        """Given, or whether the server's archive is a directory here: then capture runs on the host whose paths these are."""
        if self._local is None:
            directory = self.archive()
            if directory is None:
                return False
            self._local = os.path.isdir(directory)
        return self._local

    # -- archive
    def archive(self):
        """The archive directory. A resolver (OpenCodeAPI.media_archive) is asked until it answers, at most once a minute:
        while the server cannot say, identities use what the message itself holds."""
        value = self._archive_arg
        if callable(value):
            if self._resolved is not None:
                return self._resolved
            if self._asked is not None and time.monotonic() - self._asked < 60:
                return None
            self._asked = time.monotonic()
            try:
                value = value()
            except Exception:
                return None
        value = value.rstrip("/") if isinstance(value, str) and value.startswith("/") else None
        if callable(self._archive_arg):
            self._resolved = value
        return value

    def _held(self, directory):
        try:
            moved = os.stat(directory).st_mtime_ns
            if moved != self._stamp:
                self._names = sorted(n for n in os.listdir(directory) if ARCHIVE_NAME.fullmatch(n))
                self._stamp = moved
        except OSError:
            return []
        return self._names

    def resolve(self, reference):
        """The absolute archive file a reference names (a media:<hash> handle, or a path or name of a hash-named file), else None."""
        if not isinstance(reference, str):
            return None
        handle = HANDLE.fullmatch(reference)
        if handle:
            return self.by_hash(handle[1])
        name = reference.rsplit("/", 1)[-1]
        return self.by_hash(name) if ARCHIVE_NAME.fullmatch(name) else None

    def by_hash(self, prefix):
        """The one archive file whose name starts with this hash prefix, else None (none, or several)."""
        directory = self.archive()
        if not directory:
            return None
        with self._lock:
            names = self._held(directory)
            at = bisect_left(names, prefix)
            found = [n for n in names[at:at + 2] if n.startswith(prefix)]
        return f"{directory}/{found[0]}" if len(found) == 1 else None

    def archived(self, path, mime=None):
        """Facts of an archive file: its hash is its name, its size its stat; pixels or seconds from its header."""
        name = path.rsplit("/", 1)[-1]
        match = ARCHIVE_NAME.fullmatch(name)
        if not match:
            return None
        with self._lock:
            hit = self._archived.get(name)
            if hit is not None:
                self._archived.move_to_end(name)
                self.counts["cache_hits"] += 1
                return dict(hit)
        facts = {"file": path, "sha256": match[1], "from": "archive"}
        info = _regular(path)
        if info is not None:
            facts["bytes"] = info.st_size
            facts.update(self._look(path, mime))
        else:
            facts["in_archive"] = False
        with self._lock:
            if info is not None:
                self._archived[name] = dict(facts)
                while len(self._archived) > CACHE_ENTRIES:
                    self._archived.popitem(last=False)
        return facts

    # -- local files
    def local_file(self, path, mime=None, *, event_time=None):
        """Facts of a local file as capture finds it, hashed once per version. None when it is not a regular file here."""
        if not self.local or not isinstance(path, str):
            return None
        if path.startswith("file://"):
            from urllib.parse import unquote
            path = unquote(path[len("file://"):])
        if not path.startswith("/"):
            return None
        info = _regular(path)
        if info is None:
            return None
        key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        with self._lock:
            hit = self._files.get(key)
            if hit is not None and hit.get("file") == path:
                self._files.move_to_end(key)
                self.counts["cache_hits"] += 1
                facts = dict(hit)
                facts.pop("_mtime_ns", None)
                return self._dated(facts, info, event_time)
        facts = {"file": path, "bytes": info.st_size, "mtime": _mtime(info), "from": "file", "observed_at": self.clock().isoformat()}
        if info.st_size > self.hash_limit:
            facts["not_hashed"] = f"over {self.hash_limit} bytes"
        else:
            digest = _hash(path, info)
            if digest is None:
                return None
            facts["sha256"] = digest
            self.counts["hashed"] += 1
            self.counts["hashed_bytes"] += info.st_size
        facts.update(self._look(path, mime))
        with self._lock:
            self._files[key] = {**facts, "_mtime_ns": info.st_mtime_ns}
            while len(self._files) > CACHE_ENTRIES:
                self._files.popitem(last=False)
        return self._dated(facts, info, event_time)

    @staticmethod
    def _dated(facts, info, event_time):
        when = _epoch(event_time)
        if when is not None and info.st_mtime_ns / 1e9 > when + 1:
            facts["modified_after_event"] = True
        return facts

    def _look(self, path, mime):
        head = _read_head(path, 64 * 1024) or b""
        shape = _shape(mime, head)
        if not shape and head[:2] == b"\xff\xd8" and len(head) == 64 * 1024:
            shape = _shape(mime, _read_head(path) or b"")  # a JPEG whose metadata comes before its frame header
        if not shape and _timed_media(mime):
            shape = self._probe(path)
        return shape

    def _probe(self, path):
        """Seconds (and pixels of a video) from ffprobe: headers only, CPU only, bounded in time. {} when it cannot say."""
        if not self.ffprobe:
            return {}
        env = {"PATH": "/usr/bin:/bin", "CUDA_VISIBLE_DEVICES": "", "LC_ALL": "C"}
        try:
            done = subprocess.run([*self.nice, self.ffprobe, "-v", "error", "-hide_banner", "-print_format", "json",
                                   "-show_entries", "format=duration:stream=codec_type,width,height", "--", path],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=PROBE_SECONDS, env=env)
            self.counts["probed"] += 1
            report = json.loads(done.stdout or b"{}")
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}
        out = {}
        try:
            seconds = float((report.get("format") or {}).get("duration"))
            if seconds >= 0:
                out["duration_s"] = round(seconds, 3)
        except (TypeError, ValueError):
            pass
        for stream in report.get("streams") or ():
            if stream.get("codec_type") == "video" and isinstance(stream.get("width"), int) and isinstance(stream.get("height"), int):
                out.update(width=stream["width"], height=stream["height"])
                break
        return out

    # -- one item
    def item(self, *, kind, mime, name=None, raw=None, digest_hex=None, archived=None, origin=None, origin_host=None,
             note_bytes=None, event_time=None):
        """The identity of one file item of a message, or None when nothing is known of it.

        ``raw``: its bytes, when the message holds them (decoded once by the caller), ``digest_hex`` their sha256 if known.
        ``archived``: core's reference to its lossless original (handle or path). ``origin``: where it came from (a URI or path),
        ``origin_host``: the host label of that path in an SSH view: a path of another host is named, never looked at here.
        Unlabelled and "controller" (the host running core, beside which capture runs) are this host's, when ``local``."""
        out = {"kind": kind, "mime": mime or "file", **({"name": name} if name else {})}
        if origin:
            out["origin"] = origin if origin_host is None else f"{origin_host}: {origin}"
        found = None
        if archived:
            file = self.resolve(archived) if not archived.startswith("/") else archived
            found = self.archived(file, mime) if file else None
            if found is None:
                handle = HANDLE.fullmatch(archived)
                found = {"from": "archive", "in_archive": False,
                         **({"sha256": handle[1]} if handle and len(handle[1]) == 64 else {})}
            if note_bytes is not None and "bytes" not in found:
                found["bytes"] = note_bytes
        elif isinstance(raw, (bytes, bytearray)):
            found = self._inline(bytes(raw), mime, digest_hex)
        elif origin and origin_host in LOCAL_HOSTS:
            found = self.local_file(origin, mime, event_time=event_time)
        if not found:
            return out if origin else None
        out.update(found)
        return out

    def _inline(self, raw, mime, digest_hex=None):
        digest_hex = digest_hex or hashlib.sha256(raw).hexdigest()
        found = {"sha256": digest_hex, "bytes": len(raw), "from": "inline"}
        file = self.by_hash(digest_hex + ".")
        if file:
            found.update(file=file, in_archive=True)
        shape = _shape(mime, raw[:HEADER_BYTES])
        if not shape and _timed_media(mime) and file:
            shape = {k: v for k, v in (self.archived(file, mime) or {}).items() if k in ("width", "height", "duration_s")}
        found.update(shape)
        return found


def _epoch(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _mtime(info):
    return datetime.fromtimestamp(info.st_mtime_ns / 1e9, timezone.utc).isoformat()


def current(identity):
    """Whether the file an identity names is still that version here, by stat alone: "unchanged" (an archive file that is
    there, or a file of the same size and mtime), "changed", "missing", or None when it cannot be said (no path or size)."""
    file = identity.get("file")
    if not isinstance(file, str) or not file.startswith("/"):
        return None
    info = _regular(file)
    if info is None:
        return "missing"
    if identity.get("from") == "archive" or (identity.get("from") == "inline" and identity.get("in_archive")):
        return "unchanged" if identity.get("bytes") in (None, info.st_size) else "changed"
    if not isinstance(identity.get("bytes"), int) or not identity.get("mtime"):
        return None
    return "unchanged" if (info.st_size, _mtime(info)) == (identity["bytes"], identity["mtime"]) else "changed"


def _regular(path):
    try:
        info = os.stat(path, follow_symlinks=False)
    except (OSError, ValueError):
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _open(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    return os.fdopen(fd, "rb")


def _read_head(path, limit=HEADER_BYTES):
    try:
        with _open(path) as stream:
            return stream.read(limit)
    except OSError:
        return None


def _hash(path, info):
    """sha256 of the file, None if it is not the version stat saw (changed while read) or cannot be read."""
    digest = hashlib.sha256()
    try:
        with _open(path) as stream:
            if os.fstat(stream.fileno()).st_ino != info.st_ino:
                return None
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
            after = os.fstat(stream.fileno())
    except OSError:
        return None
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        return None
    return digest.hexdigest()


def matches(entry, identity):
    """Whether a recalled media entry (retrieval._media, after MediaArchive.verify) is the item an identity was stated for: the
    same archived hash, or the same path."""
    path, sha = entry.get("path"), identity.get("sha256")
    if isinstance(path, str) and sha:
        handle = HANDLE.fullmatch(path)
        if handle and sha.startswith(handle[1]):
            return True
        named = ARCHIVE_NAME.fullmatch(path.rsplit("/", 1)[-1])
        if named and named[1] == sha:
            return True
    places = {identity.get("origin"), identity.get("file")} - {None}
    return bool(places & ({entry.get("path"), entry.get("origin")} - {None}))
