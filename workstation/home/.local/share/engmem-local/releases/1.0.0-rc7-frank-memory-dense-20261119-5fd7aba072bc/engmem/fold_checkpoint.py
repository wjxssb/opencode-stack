"""Verified journal folds kept across restarts (2026-10-21).

A long session's verified fold (sources.owner._Fold) took ~24 s to rebuild after every bridge or capture restart (7 699
journal entries, 448 MB of owner material for one session): the first recalls of it after a restart all hit their
deadline. A fold is a pure function of the hash-chained journal prefix it verified, so it can be kept: this store
writes a reader's verified folds of long journals to a private directory and restores one when the same reader code,
memory epoch, owner, session and cache key ask for it again.

Never authoritative: a restored fold is only the starting point of the next read, which continues the journal after
the fold's last verified entry. The owner checks that cursor (its entry must still carry the fold's sha256) and every
later entry is verified against the fold exactly as for a fold kept in memory; the snapshot's final checks (head,
rows, frames, sequence, scope, privacy) run on every read. A checkpoint that fails any check -- MAC, schema, release,
epoch, owner, session, key, or a cursor the owner refuses -- is deleted and the session is read from its first entry.

Files are HMAC-SHA256 sealed with a per-directory random key (0600), so a corrupted or substituted file is refused
before it is unpickled. Bounded: at most CHECKPOINT_FILES files and CHECKPOINT_BYTES bytes per directory (least
recently written first), written at most every CHECKPOINT_EVERY_S per session, in the background.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import pickle
import stat
import threading
import time
import zlib

SCHEMA = 'engmem.fold-checkpoint/v1'
MEMO_SCHEMA = 'engmem.fold-memo/v1'
MEMO_EVERY_S = 60
CHECKPOINT_MIN_ENTRIES = 500
# Rows a fold has seen that are worth keeping it for, however few its entries: one tool output of 43 MB took a 1 600-entry
# journal to 385 MB.
CHECKPOINT_MIN_ROW_BYTES = 8 * 1024 * 1024
CHECKPOINT_FILES = 128
CHECKPOINT_BYTES = 512 * 1024 * 1024
CHECKPOINT_EVERY_S = 300
# The modules whose code makes, continues and verifies a fold (sources.owner._Fold and _fold_entry, the remote reader's
# continuation, sources.integrity.object_fields). A checkpoint is bound to their digest, not to the whole release: bound to the
# release's code, every memory release made every reader rebuild long sessions from T0 (2026-10-22: a restarted gate's
# 35 s rebuild of a 7.5 MB session outlived Hindsight's 20 s reserve limit, so that session's retains failed without
# reaching a model). The file format is versioned by SCHEMA; a restore still checks every field (_Fold.restore).
FOLD_CODE = ('sources/owner.py', 'sources/remote_owner.py', 'sources/integrity.py')


def fold_code_digest():
    root = Path(__file__).parent
    digest = hashlib.sha256()
    for relative in FOLD_CODE:
        digest.update(relative.encode() + b'\0' + hashlib.sha256((root / relative).read_bytes()).digest())
    return digest.hexdigest()


def _private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('fold_checkpoint_directory_not_private')
    return path


def _key(directory):
    path = directory / 'key'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raw = os.urandom(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(raw)
        return raw
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_size != 32:
            raise ValueError('fold_checkpoint_key_invalid')
        return stream.read()


class FoldCheckpoints:
    def __init__(self, directory, *, binding):
        """``binding``: what every checkpoint is bound to besides its session (reader code digest, memory epoch, owner
        id); a checkpoint written under another binding is never restored."""
        self.dir = _private_dir(directory)
        self._key = _key(self.dir)
        self.binding = json.dumps(binding, sort_keys=True)
        self._written = {}
        self._memo_written = {}
        self._lock = threading.Lock()
        self.stats = {'written': 0, 'restored': 0, 'refused': 0, 'deleted': 0, 'write_errors': 0, 'skipped': 0}

    def _path(self, sid):
        return self.dir / (hashlib.sha256(sid.encode()).hexdigest()[:32] + '.fold')

    def _header(self, sid, key, state):
        return {'schema': SCHEMA, 'binding': self.binding, 'session': sid,
                'cache_key': list(key),
                'revision': state.revision, 'previous': state.previous}

    def save(self, sid, key, state, *, background=True):
        """Write ``state`` (a verified fold no one mutates any more) in the background, if it is worth keeping."""
        if state.revision < CHECKPOINT_MIN_ENTRIES and sum(state.row_bytes.values()) < CHECKPOINT_MIN_ROW_BYTES:
            return False
        now = time.monotonic()
        with self._lock:
            last = self._written.get(sid)
            if last is not None and now - last[0] < CHECKPOINT_EVERY_S and last[1] == state.revision:
                return False
            if last is not None and now - last[0] < CHECKPOINT_EVERY_S:
                self.stats['skipped'] += 1
                return False
            self._written[sid] = (now, state.revision)
        if background:
            threading.Thread(target=self._write, args=(sid, key, state), name='fold-checkpoint', daemon=True).start()
        else:
            self._write(sid, key, state)
        return True

    def _write(self, sid, key, state):
        try:
            header = json.dumps(self._header(sid, key, state), sort_keys=True).encode()
            body = zlib.compress(pickle.dumps(state.__dict__, protocol=5), 1)
            mac = hmac.new(self._key, len(header).to_bytes(4, 'big') + header + body, hashlib.sha256).digest()
            path = self._path(sid)
            tmp = path.with_name(path.name + '.tmp-' + os.urandom(6).hex())
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as out:
                out.write(mac + len(header).to_bytes(4, 'big') + header + body)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
            self.stats['written'] += 1
            self._bound()
        except Exception:
            self.stats['write_errors'] += 1

    def _bound(self):
        files = sorted((p for p in self.dir.glob('*.fold')), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and (len(files) > CHECKPOINT_FILES or total > CHECKPOINT_BYTES):
            victim = files.pop(0)
            total -= victim.stat().st_size
            victim.unlink(missing_ok=True)
            victim.with_suffix('.memo').unlink(missing_ok=True)
            self.stats['deleted'] += 1

    def load(self, sid, make):
        """(cache key, fold) kept for ``sid``, the fold rebuilt by ``make(dict)``, or None (absent or refused). The
        caller uses the fold only under that exact key."""
        path = self._path(sid)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            with os.fdopen(fd, 'rb') as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_size > CHECKPOINT_BYTES:
                    raise ValueError('shape')
                raw = stream.read()
            mac, size = raw[:32], int.from_bytes(raw[32:36], 'big')
            header, body = raw[36:36 + size], raw[36 + size:]
            if not hmac.compare_digest(mac, hmac.new(self._key, raw[32:36] + header + body, hashlib.sha256).digest()):
                raise ValueError('mac')
            meta = json.loads(header)
            if (meta.get('schema') != SCHEMA or meta.get('binding') != self.binding or meta.get('session') != sid
                    or not isinstance(meta.get('cache_key'), list) or not meta['cache_key'] or meta['cache_key'][0] != sid):
                raise ValueError('binding')
            state = make(pickle.loads(zlib.decompress(body)))
            if state.revision != meta['revision'] or state.previous != meta['previous']:
                raise ValueError('content')
            self.stats['restored'] += 1
            return tuple(meta['cache_key']), state
        except Exception:
            self.stats['refused'] += 1
            self.discard(sid)
            return None

    def discard(self, sid):
        try:
            self._path(sid).unlink()
            self.stats['deleted'] += 1
        except FileNotFoundError:
            pass
        self._path(sid).with_suffix('.memo').unlink(missing_ok=True)

    def save_memo(self, sid, memo, code):
        """What a consumer learned from a session's journal up to a revision, so a restart continues instead of replaying it:
        each owner's revision, head sha, learned secrets, private flag and what the journal's recall inputs were. As private
        as a fold, which holds owner entries (0700 directory, 0600 file, sealed). At most one write per MEMO_EVERY_S a session."""
        now = time.monotonic()
        with self._lock:
            last = self._memo_written.get(sid)
            if last is not None and now - last < MEMO_EVERY_S:
                return False
            self._memo_written[sid] = now
        try:
            header = json.dumps({'schema': MEMO_SCHEMA, 'binding': self.binding, 'session': sid, 'code': code}, sort_keys=True).encode()
            body = zlib.compress(pickle.dumps(memo, protocol=5), 1)
            mac = hmac.new(self._key, len(header).to_bytes(4, 'big') + header + body, hashlib.sha256).digest()
            path = self._path(sid).with_suffix('.memo')
            tmp = path.with_name(path.name + '.tmp-' + os.urandom(6).hex())
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as out:
                out.write(mac + len(header).to_bytes(4, 'big') + header + body)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
            self.stats['memos_written'] = self.stats.get('memos_written', 0) + 1
            return True
        except Exception:
            self.stats['write_errors'] += 1
            return False

    def load_memo(self, sid, code):
        """The memo kept for ``sid`` under this binding and code, or None (absent or refused, and then deleted)."""
        path = self._path(sid).with_suffix('.memo')
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            with os.fdopen(fd, 'rb') as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_size > CHECKPOINT_BYTES:
                    raise ValueError('shape')
                raw = stream.read()
            mac, size = raw[:32], int.from_bytes(raw[32:36], 'big')
            header, body = raw[36:36 + size], raw[36 + size:]
            if not hmac.compare_digest(mac, hmac.new(self._key, raw[32:36] + header + body, hashlib.sha256).digest()):
                raise ValueError('mac')
            meta = json.loads(header)
            if (meta.get('schema') != MEMO_SCHEMA or meta.get('binding') != self.binding or meta.get('session') != sid or meta.get('code') != code):
                raise ValueError('binding')
            self.stats['memos_restored'] = self.stats.get('memos_restored', 0) + 1
            return pickle.loads(zlib.decompress(body))
        except Exception:
            self.stats['refused'] += 1
            path.unlink(missing_ok=True)
            return None


def attach(reader, cfg, role):
    """Give a remote owner reader its checkpoint store (state/fold-checkpoints/<role>), bound to the fold code
    (FOLD_CODE), the bank's memory epoch and the reader's logical owner. Any failure leaves the reader without one
    (folds are then rebuilt after a restart, as before)."""
    try:
        from . import config as C
        directory = C.state_path(cfg, 'fold-checkpoints', role)
        # A large session's material is spilled to sqlite's temporary file (unlinked at birth): this reader's private directory.
        spill = C.state_path(cfg, 'spill', role)
        spill.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.environ['SQLITE_TMPDIR'] = str(_private_dir(spill))
    except Exception:
        return None
    return attach_dir(reader, directory)


def attach_dir(reader, directory):
    """attach() for a caller that knows the bank's state directory but not its config (the gate's per-job readers)."""
    if not getattr(reader, 'remote', False) or getattr(reader, 'epoch', None) is None:
        return None
    try:
        store = FoldCheckpoints(directory, binding={'fold_code': fold_code_digest(), 'epoch': reader.epoch, 'owner': reader.owner_id})
    except Exception:
        return None
    reader.checkpoints = store
    return store

