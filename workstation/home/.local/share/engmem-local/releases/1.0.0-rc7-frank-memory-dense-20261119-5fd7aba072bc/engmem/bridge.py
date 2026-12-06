"""Recall/status bridge for the OpenCode adapter. Loopback only, bearer auth, fail-open.

The adapter sends the session's location directory and session ID; the bridge
re-derives scope itself (git identity of the directory) and verifies through
OpenCode's read-only API that the session really lives in that directory, so a
caller cannot read another project's memory by naming it.
"""
from __future__ import annotations

import copy
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
from pathlib import Path
import threading
import time
import uuid

from . import memtrim
from . import config as C
from .deliver import Hindsight
from .retrieval import INTENT_NAMES, Router, extend_short_query, terms
from .scope import resolve
from .session_privacy import privacy_allowed
from .sources.opencode import ExportError, OpenCodeAPI
from .store import Store
from .tokens import TokenCounter

log = logging.getLogger("engmem.bridge")


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.lat = {"auto": [], "manual": [], "deep": []}
        self.counts = {}
        self.tokens = []
        self.recent = []

    def add(self, mode, ms, status, tier, frame_tokens, reason=None):
        with self.lock:
            self.lat.setdefault(mode, []).append(ms)
            self.lat[mode] = self.lat[mode][-2000:]
            for k in (f"mode:{mode}", f"status:{status}", f"tier:{tier}"):
                self.counts[k] = self.counts.get(k, 0) + 1
            if frame_tokens is not None:
                self.tokens = (self.tokens + [frame_tokens])[-2000:]
            self.recent = (self.recent + [(status, reason)])[-200:]

    def bump(self, key):
        with self.lock:
            self.counts[key] = self.counts.get(key, 0) + 1

    def snapshot(self):
        def pct(xs, p):
            if not xs:
                return None
            s = sorted(xs)
            return round(s[min(len(s) - 1, int(p / 100 * len(s)))], 1)
        with self.lock:
            out = {"counts": dict(self.counts)}
            for mode, xs in self.lat.items():
                out[f"latency_ms_{mode}"] = {"n": len(xs), "p50": pct(xs, 50), "p95": pct(xs, 95), "p99": pct(xs, 99)}
            out["frame_tokens"] = {"n": len(self.tokens), "p50": pct(self.tokens, 50), "p95": pct(self.tokens, 95),
                                   "max": max(self.tokens) if self.tokens else None}
            total = sum(v for k, v in self.counts.items() if k.startswith("status:"))
            hits = self.counts.get("status:available", 0) + self.counts.get("status:partial", 0)
            out["hit_rate"] = round(hits / total, 3) if total else None
            out["unavailable_rate"] = round(self.counts.get("status:unavailable", 0) / total, 3) if total else None
            # Lifetime counters are retained; a recent window shows whether a repair actually improved service.
            # A source-bearing frame is a retrieval hit, not measured answer accuracy or model adoption.
            recent = {}
            reasons = {}
            for status, reason in self.recent:
                recent[status] = recent.get(status, 0) + 1
                if status == 'unavailable':
                    key = reason or 'provider_unavailable'
                    reasons[key] = reasons.get(key, 0) + 1
            n = len(self.recent)
            out['recent'] = {'n': n, 'window': 200, 'counts': recent, 'unavailable_reasons': reasons,
                             'hit_rate': round(sum(recent.get(k, 0) for k in ('available', 'partial')) / n, 3) if n else None,
                             'response_availability': round(sum(recent.get(k, 0) for k in ('available', 'partial', 'empty')) / n, 3) if n else None}
            out['hit_rate_semantics'] = 'source_bearing_frame_rate; answer_accuracy_not_measured'
            return out


# One automatic recall verifies the owner journal up to five times (scope, admission, post-retrieval
# admission, source sessions, final scope): ~0.3 s each warm over the SSH link and seconds cold, so the
# 1.4 s automatic deadline failed on every medium or long session (2026-10-17). A verified snapshot is
# reused only while the owner's point-read probe (journal head, event sequence, frames, session row,
# message counts) of the session AND OF EVERY ANCESTOR it was verified with, and the reader's pinned
# identity, are unchanged; for at most SNAPSHOT_REUSE_S, which is only a performance bound. The reader
# state that snapshot loaded is restored with it.
#
# 2026-10-18 (memory audit P1, reproduced offline): the key used to probe the session alone, so a parent
# deleted, made private or moved to another scope while the child was unchanged was served from cache for
# up to 5 s. Now the lineage is part of the key: a result is cached only when the probe of the session and
# its ancestors, taken before the full read with the lineage known from the previous read, equals the probe
# after it with the lineage the read returned (nothing in the lineage changed while it was read, and the
# lineage itself did not change). A first read of a session with ancestors is therefore never cached; a
# result with an incomplete ancestry is never cached. A reparent changes the child's own session row.
SNAPSHOT_REUSE_S = 60.0


def _trim_heap():
    """Return freed heap to the system after a large owner read (glibc keeps it otherwise: the bridge stayed at
    ~1 GB RSS after reading 6 MB sessions, 2026-10-20). Best effort; nothing else changes."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass
# One startup cache-warming read (warm_caches): a recall-sized wait at most, so a restart never starves recalls.
WARM_CACHE_READ_S = 3.0
WARM_CACHE_TOTAL_S = 15.0
SNAPSHOT_REUSE_MAX = 64
SNAPSHOT_REUSE_BYTES = 128 * 1024 * 1024
_SNAPSHOT_STATE = ("_remote_scopes", "_pages", "_remote_outputs", "_remote_output_bindings", "_remote_acp_checks")


def _snapshot_estimate(owner, result):
    """_snapshot_bytes with the reader's cached message rows counted from their measured size instead of walked.

    The exact walk cost 45 ms per 3 MB session on every cache store, linear in session size (2026-10-24). A row object
    the reader keeps across reads (remote_owner.cached_row) is measured once, when first retained; everything else in
    the snapshot (its own containers, the recovered privacy items, ancestors, watermarks) is walked as before.
    """
    sizer = getattr(owner, 'row_object_bytes', None)
    if sizer is None:
        return _snapshot_bytes(result)
    import sys
    pending, seen, size = [result], set(), 0
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, dict):
            known = sizer(item)
            if known is not None:
                size += known
                continue
            size += sys.getsizeof(item); pending.extend(item.keys()); pending.extend(item.values())
        elif isinstance(item, (list, tuple, set)):
            size += sys.getsizeof(item); pending.extend(item)
        else:
            size += sys.getsizeof(item)
    return size


def _snapshot_bytes(value):
    """Bound retained Python objects, counting shared immutable bodies once."""
    import sys
    pending, seen, size = [value], set(), 0
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item)); size += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys()); pending.extend(item.values())
        elif isinstance(item, (list, tuple, set)):
            pending.extend(item)
    return size


def _lineage(result):
    """The ancestor session ids a verified snapshot was read with, or None when its ancestry is not complete."""
    if not isinstance(result, dict) or result.get("ancestry_privacy_complete") is False:
        return None
    ancestors = result.get("ancestors", [])
    if not isinstance(ancestors, list):
        return None
    ids = tuple(a.get("session_id") if isinstance(a, dict) else None for a in ancestors)
    return ids if all(isinstance(i, str) and i for i in ids) else None


_recall_deadline = threading.local()


class _RecallOwnerLock:
    """Background replay may finish; a recall only waits until its own deadline.

    Instrumented (2026-10-20 recall-deadline repair): the recall's trace gets the time it waited for the reader lock
    (owner_lock_wait_us) and, when the deadline struck while waiting, who held the lock and for how long
    (deadline_cause owner_lock_wait, lock_holder recall|warm|other, lock_held_ms). The holder is the outermost
    acquisition of the reentrant lock; it is written only while the lock is held."""
    def __init__(self, lock):
        self.lock = lock
        self.holder, self.depth, self.label = None, 0, 'reader'

    def __enter__(self):
        from .recall_trace import current
        at = getattr(_recall_deadline, 'at', None)
        trace, started = current(), time.monotonic()
        if at is None:
            self.lock.acquire()
        else:
            remaining = at - started
            if remaining <= 0:
                if trace:
                    trace.attrs.setdefault('deadline_cause', 'deadline_before_lock')  # its own read took the budget
                raise TimeoutError('remote_owner_lock_deadline')
            if not self.lock.acquire(timeout=remaining):
                holder = self.holder
                if trace:
                    trace.bump('owner_lock_timeouts')
                    trace.set(deadline_cause='owner_lock_wait', lock_holder=holder[0] if holder else None,
                              lock_held_ms=round((time.monotonic() - holder[1]) * 1000) if holder else None,
                              lock_holder_thread=holder[2] if holder else None, lock_reader=self.label,
                              lock_waiter_thread=threading.current_thread().name)
                raise TimeoutError('remote_owner_lock_deadline')
        if trace:
            trace.bump('owner_lock_wait_us', int((time.monotonic() - started) * 1e6))
        self.depth += 1
        if self.depth == 1:
            name = threading.current_thread().name
            self.holder = ('warm' if name == 'owner-scope-warm' else 'recall' if trace else 'other', time.monotonic(), name)
        return self

    def __exit__(self, *args):
        self.depth -= 1
        if self.depth == 0:
            self.holder = None
        self.lock.release()


def bound_owner_reads(owner):
    """An owner read made for a recall ends with that recall (2026-10-20).

    A read waits up to the reader's own timeout on each socket operation, and the owner stalls for seconds when the
    host is short of memory (identity round trips of 7.8 s and failed 8-12 s scope reads measured on 2026-10-20). The
    1.4 s automatic recall checks its deadline only between stages, so one recall kept reading for up to 34 s after
    its client had gone, holding the reader lock and one of the two admission slots while later recalls queued
    behind it. Each request now gets at most the recall's remaining time; past the deadline none is sent. A read cut
    short fails like any unreachable owner, so every caller fails closed exactly as before. Reads outside a recall
    (no deadline on this thread) keep the reader's timeout.
    """
    original = getattr(owner, "_request", None)
    if original is None:
        return owner
    from .sources.owner import OwnerExportError

    def request(path, body=None, *, timeout=None):
        at = getattr(_recall_deadline, "at", None)
        if at is not None:
            remaining = at - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("remote_owner_read_deadline")
            timeout = remaining if timeout is None else min(timeout, remaining)
        from .recall_trace import current
        trace, began = current(), time.monotonic()
        try:
            return original(path, body, timeout=timeout)
        except OwnerExportError as exc:
            if at is not None and time.monotonic() >= at:
                raise TimeoutError("remote_owner_read_deadline") from exc
            raise
        finally:
            if trace is not None:
                # Each owner request of this recall: endpoint tail and milliseconds (2026-10-20 instrumentation).
                calls = trace.attrs.setdefault("owner_calls", [])
                if len(calls) < 32:
                    calls.append([str(path).rsplit("/", 1)[-1], round((time.monotonic() - began) * 1000),
                                  threading.current_thread().name[:12]])

    owner._request = request
    lock = getattr(owner, '_remote_lock', None)
    if isinstance(lock, type(threading.RLock())):
        owner._remote_lock = _RecallOwnerLock(lock)
    return owner


SWEEP_S = 60.0


class SessionAffineOwner:
    """The bridge's owner reader, with a second, independent reader for large task trees (2026-10-20).

    Every owner read takes the reader's one lock for the whole read, and the owner serves one export at a time: while
    one 6 MB session was exported cold (20-55 s on this host), a 57 KB session's scope read in another process waited
    15 s, and in the bridge every recall waited for the reader lock until its deadline (45 of 54 lineage_resolution
    deadlines of a 72-recall benchmark waited for a background warm read that had held it for 24-46 s).

    Large is a property of the session, from the owner's own light probe (messages.sum_bytes; HEAVY_BYTES): a task tree
    with a large session in it (the session or any ancestor) reads on the second reader, everything else on the first.
    A small session's recall therefore never waits for a large one's read. Each reader is the unchanged verified reader
    with its own lock, caches and pin: nothing is copied between them, every snapshot is verified by the reader that
    serves it, and a whole tree shares one reader, so a child's snapshot, its ancestors' folds and the turn-start check
    read the same caches. Session-independent calls (probes, owner identity, the source fence's lock) stay on the
    first reader. A probe failure classifies nothing and the session reads on the first reader, as before this split.
    """
    HEAVY_BYTES = 1 << 20
    # One reader per large tree (2026-10-20: with one shared second reader, a large tree's recall with a warm cache
    # waited 2-12 s for another large tree's warm read). The least recently used beyond HEAVY_READERS is dropped (its
    # caches with it, as after any eviction); a large session costs one reader ~30 MB (a 6.9 MB session: 22.9 MB retained
    # snapshot, a 6.3 MB fold), so the bound keeps memory bounded.
    HEAVY_READERS = 8
    HEAVY_IDLE_S = 900.0
    CLASSIFY_TTL_S = 600
    # A scope read that failed for the session's own state (not a timeout) fails the same way while the owner probe
    # of that session is unchanged (2026-10-20: one 6 MB session's export ran 37 s and ended remote_owner_scope_unavailable
    # on every recall).
    FAILED_TTL_S = 600
    OVERSIZE_TTL_S = 600
    DETERMINISTIC = ('remote_owner_scope_unavailable', 'remote_owner_scope_invalid', 'remote_owner_scope_projection:')

    def __init__(self, primary, make_heavy):
        self.__dict__.update(_primary=primary, _make_heavy=make_heavy, _heavy={}, _sizes={}, _parents={},
                             _route_lock=threading.Lock(), _failed={})

    def __getattr__(self, name):
        return getattr(self.__dict__['_primary'], name)

    def __setattr__(self, name, value):
        setattr(self.__dict__['_primary'], name, value)

    def learn_parent(self, sid, session):
        parent = (session or {}).get('parent_id') or (session or {}).get('fork_session_id')
        if isinstance(parent, str) and parent and parent != sid:
            with self._route_lock:
                if len(self._parents) >= 65536:
                    self._parents.pop(next(iter(self._parents)))
                self._parents[sid] = parent

    def _learn(self, item):
        sid, session = item.get('session_id'), item.get('session')
        size = (item.get('messages') or {}).get('sum_bytes') if isinstance(item.get('messages'), dict) else None
        if not isinstance(sid, str):
            return
        self.learn_parent(sid, session)
        if type(size) is int:
            with self._route_lock:
                if len(self._sizes) >= 65536:
                    self._sizes.pop(next(iter(self._sizes)))
                self._sizes[sid] = (size, time.monotonic())

    def _classify(self, sid):
        """Probe the sessions of sid's lineage whose size is unknown or older than CLASSIFY_TTL_S (one light request)."""
        for _ in range(8):
            with self._route_lock:
                chain, current, seen = [], sid, set()
                while current and current not in seen:
                    seen.add(current); chain.append(current); current = self._parents.get(current)
                now = time.monotonic()
                stale = [s for s in chain if s not in self._sizes or now - self._sizes[s][1] > self.CLASSIFY_TTL_S]
            if not stale:
                return
            try:
                with self._primary._remote_lock:
                    items = self._primary._probe_rows(stale)
            except Exception:
                return
            for item in items:
                self._learn(item)
            with self._route_lock:
                if all(s in self._sizes for s in stale) and self._parents.get(chain[-1]) is None:
                    return  # the top of the chain is known and has no parent

    def _tree(self, sid):
        """The root of sid's known lineage when the tree has a large session in it, else None (caller holds the lock)."""
        current, seen, heavy = sid, set(), False
        while current and current not in seen:
            seen.add(current)
            heavy = heavy or self._sizes.get(current, (0, 0))[0] >= self.HEAVY_BYTES
            parent = self._parents.get(current)
            if not parent:
                break
            current = parent
        return current if heavy else None

    def is_heavy(self, sid):
        self._classify(sid)
        with self._route_lock:
            return self._tree(sid) is not None

    def reader_for(self, sid):
        self._classify(sid)
        with self._route_lock:
            root = self._tree(sid)
            if root is None:
                return self._primary
            reader = self._heavy.pop(root, None)
            if reader is None:
                reader = self._make_heavy()
                if hasattr(reader._remote_lock, 'label'):
                    reader._remote_lock.label = 'heavy'
                if hasattr(self._primary._remote_lock, 'label'):
                    self._primary._remote_lock.label = 'primary'
            self._heavy[root] = reader
            now = time.monotonic()
            used = self.__dict__.setdefault('_heavy_used', {})
            used[root] = now
            # Each holds up to 176 MB of caches for its tree (bodies, parsed rows, folds): nine of them were the bridge's 1.4 GB. One left
            # idle goes, and its verified fold comes back from disk when the tree is used again.
            for other in [key for key, at in used.items() if now - at > self.HEAVY_IDLE_S]:
                self._heavy.pop(other, None)
                used.pop(other, None)
            while len(self._heavy) > self.HEAVY_READERS:
                used.pop(next(iter(self._heavy)), None)
                self._heavy.pop(next(iter(self._heavy)))
            return reader

    def sweep(self):
        """A reader left idle goes though nothing asks for another, and the rest forget what they keep of idle sessions."""
        now = time.monotonic()
        with self._route_lock:
            used = self.__dict__.setdefault('_heavy_used', {})
            for other in [key for key, at in used.items() if now - at > self.HEAVY_IDLE_S]:
                self._heavy.pop(other, None)
                used.pop(other, None)
            readers = [self._primary, *self._heavy.values()]
        for reader in readers:
            reader.forget_idle(self.HEAVY_IDLE_S)

    def failed_scope(self, sid):
        """The error of this session's last deterministic scope failure when its owner probe has not changed since."""
        known = self._failed.get(sid)
        if known is None:
            return None
        if time.monotonic() - known[1] > self.FAILED_TTL_S:
            self._failed.pop(sid, None)
            return None
        try:
            probe = self._primary.probe([sid])
        except Exception:
            return None
        if probe is None or probe != known[0]:
            self._failed.pop(sid, None)
            return None
        return known[2]

    def _remember_failure(self, sid, error):
        code = str(error)
        if not code.startswith(self.DETERMINISTIC):
            return
        try:
            probe = self._primary.probe([sid])
        except Exception:
            return
        if probe is not None:
            if len(self._failed) >= 4096:
                self._failed.pop(next(iter(self._failed)))
            self._failed[sid] = (probe, time.monotonic(), code)

    def session_directory(self, session_id):
        # remote_owner.RemoteOwnerReader.session_directory, plus the parent and size for routing (same probe).
        from .sources.opencode import ExportError
        from .sources.owner import OwnerExportError
        primary = self._primary
        with primary._remote_lock:
            item = primary._probe_rows([session_id])[0]
        if item['session'] is None:
            raise ExportError('owner_session_deleted', status=404)
        directory = item['session'].get('directory')
        if not isinstance(directory, str) or not directory.startswith('/'):
            raise OwnerExportError('remote_owner_probe_directory_invalid')
        self._learn(item)
        return directory

    def snapshot(self, session_id, consumer=None):
        value = self.reader_for(session_id).snapshot(session_id, consumer)
        self.learn_parent(session_id, value.get('session') or value.get('last_session') if isinstance(value, dict) else None)
        return value

    def scope_snapshot(self, account_id, directory, session_id):
        from .sources.owner import OwnerExportError
        from .recall_trace import current
        cached = self.failed_scope(session_id)
        if cached is not None:
            if current():
                current().set(scope_failure_cached=cached)
            raise OwnerExportError(cached)
        try:
            scope, value = self.reader_for(session_id).scope_snapshot(account_id, directory, session_id)
        except OwnerExportError as error:
            self._remember_failure(session_id, error)
            raise
        self.learn_parent(session_id, value.get('session') or value.get('last_session') if isinstance(value, dict) else None)
        return scope, value

    def scope_for(self, account_id, directory, session_id):
        return self.scope_snapshot(account_id, directory, session_id)[0]

    def _cached_fold(self, sid, key=None):
        return self.reader_for(sid)._cached_fold(sid, key)

    def oversize(self, sid):
        """Whether sid's last complete verified snapshot exceeded the reuse budget within OVERSIZE_TTL_S.

        Such a session is re-verified in full on every read (a 6 MB video-download session: a 264 MB verified
        snapshot, 4-7 s per read with its fold cached, 26 s cold), which an automatic recall's 1.4 s can never hold;
        each attempt only spent the turn-start budget and the owner's time (2026-10-20). Automatic recalls of it
        answer at once (owner_snapshot_over_budget); manual and deep recalls still read it."""
        entry = (getattr(self.reader_for(sid), '__dict__', {}).get('oversize_sessions') or {}).get(sid)
        return entry is not None and time.monotonic() - entry[0] <= self.OVERSIZE_TTL_S

    def warm(self, sid):
        """Whether sid's verified fold is in its reader's cache (a membership test: it does not refresh the LRU order)."""
        return sid in (getattr(self.reader_for(sid), '_journal_cache', None) or {})

    def row_identity(self, row, sid=None):
        """remote_owner.row_identity on the reader that serves sid's tree (its rows live in that reader's cache); the
        first reader when the session is not known to be large. No probe: routing uses what the recall already learned."""
        with self._route_lock:
            root = self._tree(sid) if sid else None
            reader = self._primary if root is None else self._heavy.get(root, self._primary)
        identify = getattr(reader, 'row_identity', None)
        return identify(row, sid) if identify is not None else None


def reuse_verified_snapshots(owner):
    from .sources.owner import SUMMARY
    from .recall_trace import current as current_trace
    lock = getattr(owner, "_remote_lock", None)
    if lock is None or not hasattr(owner, "probe"):
        return owner
    original, verified, lineages = owner.snapshot, {}, {}

    def key(ids):
        try:
            probe = owner.snapshot_probe if callable(getattr(type(owner), 'snapshot_probe', None)) else owner.probe
            digest = probe(list(ids))
        except Exception:
            return None
        return None if digest is None else (tuple(ids), digest, json.dumps(getattr(owner, "expected", None), sort_keys=True, default=str))

    def snapshot(session_id, consumer=None):
        if consumer is not SUMMARY:
            return original(session_id, consumer)
        with lock:
            now = time.monotonic()
            for sid in [sid for sid, hit in verified.items() if now - hit[1] > SNAPSHOT_REUSE_S]:
                del verified[sid]
            hit = verified.get(session_id)
            if hit is not None:
                current = key((session_id,) + hit[4])
                if current is not None and current == hit[0]:
                    if current_trace():
                        current_trace().bump("cache_hits")
                    # Expire idle entries, not a continuously reverified live session.
                    verified[session_id] = (hit[0], now, *hit[2:])
                    # No copies (2026-10-24): a hit deep-copied the whole snapshot and the reader state, 97 ms for a
                    # 3 MB session and linear in its size, on every recall. Every consumer reads the snapshot and never
                    # writes to it (bridge, turn_start, admission, coordinator.owner_admission), and the reader
                    # replaces these state attributes wholesale on its next read instead of mutating them.
                    for name, value in hit[3].items():
                        setattr(owner, name, value)
                    return hit[2]
                # An unavailable probe admits nothing, but does not prove these
                # retained bytes changed. Keep them for the next *fresh* probe;
                # this call still takes the exact verification path below.
                if current is not None:
                    verified.pop(session_id, None)
            if current_trace():
                current_trace().bump("cache_misses")
                current_trace().set(snapshot_cache_miss=('unverified' if current is None else 'changed') if hit is not None else 'absent',
                                    snapshot_cache_entries=len(verified),
                                    snapshot_cache_bytes=sum(entry[5] for entry in verified.values()))
            known = lineages.get(session_id, ())
            before = key((session_id,) + known)
            result = original(session_id, consumer)
            lineage = _lineage(result)
            if lineage is None:
                lineages.pop(session_id, None)
                return result
            if len(lineages) >= SNAPSHOT_REUSE_MAX * 4 and session_id not in lineages:
                lineages.pop(next(iter(lineages)))
            lineages[session_id] = lineage
            after = key((session_id,) + lineage)
            if before is not None and lineage == known and before == after:
                if len(verified) >= SNAPSHOT_REUSE_MAX:
                    del verified[min(verified, key=lambda sid: verified[sid][1])]
                # The snapshot itself is retained (no copy, see the hit path above): it is a fresh object of this
                # read that nothing mutates, and its rows are the reader's cached row objects, shared, not duplicated.
                state = {name: getattr(owner, name) for name in _SNAPSHOT_STATE if hasattr(owner, name)}
                frozen = result
                size = _snapshot_estimate(owner, result)
                if current_trace(): current_trace().set(snapshot_retained_bytes=size)
                while verified and sum(hit[5] for hit in verified.values()) + size > SNAPSHOT_REUSE_BYTES:
                    del verified[min(verified, key=lambda sid: verified[sid][1])]
                if size <= SNAPSHOT_REUSE_BYTES:
                    verified[session_id] = (after, time.monotonic(), frozen, state, lineage, size)
                else:
                    # The session's own verified snapshot never fits (not the reader state kept beside it): every read
                    # of it re-verifies the whole session (SessionAffineOwner.oversize).
                    oversize = owner.__dict__.setdefault('oversize_sessions', {})
                    if len(oversize) >= 256:
                        oversize.pop(next(iter(oversize)))
                    oversize[session_id] = (time.monotonic(), size)
            return result

    # An instance attribute: the reader's own scope_for() calls self.snapshot() and reaches it too.
    owner.snapshot = snapshot
    return owner


class Bridge:
    def __init__(self, cfg):
        self.cfg_path = cfg["_path"]
        self.cfg = cfg
        self.cfg_loaded = time.time()
        self.key = C.secret(cfg, cfg["bridge"]["token_file"])
        self.store = Store(C.state_path(cfg, "store.db"), readonly=True)
        self.store.bind_privacy_namespace(cfg['hindsight']['service_instance_id'], cfg['hindsight'].get('privacy_epoch'), verify_only=True)
        self.hs = Hindsight(cfg["hindsight"]["url"], C.secret(cfg, cfg["hindsight"]["token_file"]), timeout=2)
        # The default family is the production memory model's (bank config bridge.tokenizer_family); without the
        # key the historical default stays. F9 (2026-10-20): the hard-coded qwen3.8 kept a never-used 105 MB
        # tokenizer resident while GLM, the model in use, loaded on the first recall.
        self.counter = TokenCounter(cfg["opencode"]["tokenizer_config"],
                                    default_family=cfg["bridge"].get("tokenizer_family", "qwen3.8"))
        # Load the pinned default CPU tokenizer before accepting requests. The
        # first automatic recall must not spend its response budget importing it.
        self.counter._load(self.counter.default_family)
        self.api = OpenCodeAPI.from_registry(cfg["opencode"]["registry"], timeout=1.0)
        from .coordinator import configured_epoch, configured_owner_reader
        self.epoch=configured_epoch(cfg)
        self.owner=None
        if self.epoch:
            self.store.bind_trusted_epoch(self.epoch,verify_only=True)
            from .fold_checkpoint import attach as attach_checkpoints
            def make_reader():
                reader = configured_owner_reader(cfg)
                # Verified folds of long journals survive a bridge restart (fold_checkpoint): one store for every reader.
                store = self.__dict__.get('_fold_checkpoints')
                if store is None:
                    store = self.__dict__['_fold_checkpoints'] = attach_checkpoints(reader, cfg, 'bridge')
                elif getattr(reader, 'remote', False):
                    reader.checkpoints = store
                return reuse_verified_snapshots(bound_owner_reads(reader))
            primary=make_reader()
            # Remote owners only: the session-affine split exists for the remote reader's single lock.
            self.owner=SessionAffineOwner(primary,make_reader) if getattr(primary,'remote',False) else primary
        self.sop = self.code = None
        try:
            from .skills.registry import SkillProvider
            self.sop = SkillProvider(cfg, self.store) if cfg.get('sop',{}).get('enabled') else None
        except Exception as exc:
            log.warning(json.dumps({"event": "sop_provider_unavailable", "error": type(exc).__name__}))
        try:
            if 'remote_owner' in cfg.get('opencode',{}):
                from .code.remote import RemoteCodeProvider
                self.code = RemoteCodeProvider(cfg,self.owner) if cfg.get("code", {}).get("enabled") else None
            else:
                from .code.provider import CodeProvider
                self.code = CodeProvider(cfg) if cfg.get("code", {}).get("enabled") else None
        except Exception as exc:
            log.warning(json.dumps({"event": "code_provider_unavailable", "error": type(exc).__name__}))
        self.router = Router(cfg, self.store, self.hs, self.counter, sop=self.sop, code=self.code)
        self.metrics = Metrics()
        from .recall_trace import TraceSink
        self.traces = TraceSink(C.state_path(cfg, "traces", "x").parent)
        self.router.trace_sink = self.traces
        self.last_proof = {}  # outcome -> wall time of the latest proof with that outcome
        self.store.db.execute("PRAGMA busy_timeout=100")
        self.admission = threading.BoundedSemaphore(2)

    def refresh_config(self):
        if time.time() - self.cfg_loaded > 30:
            try:
                self.cfg = C.load(self.cfg_path)
                self.router.r = self.cfg["retrieval"]
            except Exception:
                pass
            self.cfg_loaded = time.time()

    def session_directory(self, session_id):
        # Session location is an authorization input, so never reuse a cached value.
        owner = getattr(self, 'owner', None)
        reader = getattr(owner, 'session_directory', None)
        if getattr(owner, 'remote', False) and callable(reader):
            return reader(session_id)
        info = self.api.session(session_id)
        return (info.get("location") or {}).get("directory")

    def _scope(self, directory, session_id):
        owner=getattr(self,'owner',None)
        if 'remote_owner' in self.cfg['opencode'] and not getattr(owner,'remote',False):
            raise PermissionError('remote_owner_scope_unavailable')
        adapter=getattr(owner,'scope_for',None)
        return adapter(self.cfg['account_id'],directory,session_id) if adapter else resolve(self.cfg['account_id'],directory)

    def core(self, body):
        """L3 for a session's scope (core_layer): the same bytes until an entry changes, and only where automatic recall would answer. A session this bank has
        admitted is answered from that admission without reading the owner. One capture has not reached yet, as any session is on its first request, takes the
        proof recall takes, so its first turn carries what its later turns will and the prefix does not change between them. None: could not tell, keep what you hold."""
        from .scope import Scope
        body = body if isinstance(body, dict) else {}
        session, directory = body.get("session_id"), body.get("directory")
        r = self.cfg["retrieval"]
        if (body.get("acp_scope") not in (None, "main", "review", "subagent") or not isinstance(session, str) or not isinstance(directory, str)
                or (directory not in r.get("auto_recall_directories", []) and r.get("auto_recall_owner_scopes") is not True)):
            return {"text": ""}
        captured = self.store.admission(session)
        if not captured:
            try:
                scope = self._proved_scope(session, directory)
            except Exception:
                return {"text": None}
            return {"text": self.router.core_text(scope) if scope else ""}
        known = self.store.session(session)
        if (captured.get("state") != "CURRENT" or (self.epoch and captured.get("trust_epoch_id") != self.epoch["epoch_id"])
                or not known or known.get("deleted_at") or known.get("directory") != directory):
            return {"text": ""}
        return {"text": self.router.core_text(Scope(**captured["scope"]))}

    def _proved_scope(self, session, directory):
        """The scope of a session not captured yet, by the proof a full recall takes, or None if refused. LAGGING passes here though it does not for recall:
        it is the last check, so the owner has attested this scope with no gap, and all it says is that this session's own content is not committed. L3 holds
        none of that, and each of its lines is fenced by its own source on every read."""
        owner = getattr(self, "owner", None)
        if getattr(self, "epoch", None) and getattr(owner, "remote", False) and callable(getattr(type(owner), "scope_snapshot", None)):
            scope, material = owner.scope_snapshot(self.cfg["account_id"], directory, session)
            proof = self._proof(session, directory, scope, snapshot=material)
        else:
            if self.session_directory(session) != directory:
                return None
            scope = self._scope(directory, session)
            proof = self._proof(session, directory, scope)
        return scope if proof.get("allowed") or proof.get("state") == "LAGGING" else None

    def recall(self, body, *, started_at=None):
        from .recall_trace import RecallTrace, active, digest
        started=time.monotonic() if started_at is None else min(started_at,time.monotonic())
        mode=body.get('mode','auto') if isinstance(body,dict) else 'auto'
        # These stay inside the adapter's deadlines (plugin deadlineMs, manualDeadlineMs). Configurable: the limit is a bound on a hung
        # engine, and a recall that reaches it says so rather than coming back thin.
        limits=self.cfg.get('bridge') or {}
        deadline=started+float(limits.get('auto_deadline_seconds',1.4) if mode=='auto' else limits.get('manual_deadline_seconds',27.75))
        # Milliseconds from the request's start at which each stage completed.
        phases={}
        trace=RecallTrace(mode,started)
        if isinstance(body,dict):
            trace.set(session=digest(body.get('session_id')),directory=digest(body.get('directory')),
                      budget_ms=round((deadline-started)*1000))
        _recall_deadline.at=deadline
        try:
            with active(trace):
                frame,metrics=self._recall(body,deadline,lambda name:phases.__setitem__(name,round((time.monotonic()-started)*1000,1)))
            trace.set(status=frame.get('status'),reason=frame.get('reason'),tier=metrics.get('tier'),
                      sources=len(frame.get('sources') or []),frame_tokens=metrics.get('frame_tokens'),providers=metrics.get('providers'))
            self._write_trace(trace)
            return frame,{**metrics,'phases':phases,'trace':trace}
        except TimeoutError:
            trace.set(status='unavailable',reason='recall_deadline',tier='deadline')
            self._write_trace(trace)
            binding={k:body.get(k) for k in ('session_id','directory')} if isinstance(body,dict) else {}
            return {'type':'ENGINEERING_MEMORY','version':1,'status':'unavailable','binding':binding,
                    **{k:[] for k in ('current_facts','relevant_history','verified_procedures','current_code_context','documentation')},
                    'sources':[],'warnings':['recall_unavailable:deadline'],'reason':'recall_deadline'}, {'tier':'deadline','phases':phases,'trace':trace}
        except Exception as exc:
            trace.set(status='error',error=type(exc).__name__)
            self._write_trace(trace)
            raise
        finally:
            _recall_deadline.at=None

    def _write_trace(self, trace):
        """Tracing is observation only: it never changes or fails a recall."""
        sink = getattr(self, "traces", None)
        if sink is not None:
            try:
                sink.write(trace.record())
            except Exception:
                pass

    def _recall(self, body, deadline, mark=lambda name:None):
        import contextlib
        from .recall_trace import current as current_trace
        trace = current_trace()
        stage = trace.stage if trace else (lambda name: contextlib.nullcontext())
        def checkpoint():
            if time.monotonic() >= deadline:
                raise TimeoutError('recall_deadline')
        checkpoint()
        if not isinstance(body, dict):
            raise ValueError("object_required")
        mode = body.get("mode", "auto")
        directory, session_id, query = body.get("directory"), body.get("session_id"), body.get("query", "")
        if mode not in ("auto", "manual", "deep") or not isinstance(query, str) or len(query) > 4000:
            raise ValueError("invalid_query_or_mode")
        if not isinstance(directory, str) or not Path(directory).is_absolute() or not isinstance(session_id, str) or not session_id:
            raise ValueError("explicit_session_and_directory_required")
        page, budget = body.get("page", 0), body.get("budget")
        if type(page) is not int or not 0 <= page <= 100_000 or (budget is not None and (type(budget) is not int or not 0 <= budget <= 10000)):
            raise ValueError("invalid_page_or_budget")
        if body.get("model") is not None and not isinstance(body["model"], dict):
            raise ValueError("invalid_model_reference")
        self.refresh_config()
        r = self.cfg["retrieval"]
        binding = {"session_id": session_id, "directory": directory}
        empty = {"type": "ENGINEERING_MEMORY", "version": 1, "status": "empty", "binding": binding,
                 "current_facts": [], "relevant_history": [], "verified_procedures": [], "current_code_context": [],
                 "documentation": [], "sources": [], "warnings": []}
        owner = getattr(self, 'owner', None)
        # The real remote reader binds id, directory, scope and the whole lineage
        # in one fresh snapshot. Separate metadata/proof reads repeated that same
        # transaction seven times per recall. Keep one before and one after
        # retrieval; other readers retain their original checks.
        combined = bool(getattr(self, 'epoch', None) and getattr(owner, 'remote', False)
                        and callable(getattr(type(owner), 'scope_snapshot', None)))
        material = None
        try:
            with stage("owner_session"):
                actual_directory = self.session_directory(session_id) if not combined else None
        except ExportError as error:
            # A deleted owner session has no memory left to admit: its recall is
            # unavailable rather than an error, and it can never match a directory.
            if getattr(error, "status", None) != 404:
                raise
            return {**empty, "status": "unavailable", "reason": "owner_session_deleted"}, {"tier": "admission"}
        if not combined and actual_directory != directory:
            raise PermissionError("session_directory_mismatch")
        checkpoint()
        # Every agent working context recalls (user decision 2026-10-24: delegated agents keep the main agent's
        # memory): the main session, an inline review (its host session binds scope "review") and a subagent.
        # A scope this bridge does not know stays refused.
        if mode == "auto" and ((directory not in r.get("auto_recall_directories", []) and r.get('auto_recall_owner_scopes') is not True)
                              or body.get("acp_scope") not in (None, "main", "review", "subagent")):
            return {**empty, "reason": "auto_recall_not_enabled_for_scope"}, {"tier": "off"}
        if mode != "auto" and not r.get("manual_recall", True):
            return {**empty, "reason": "manual_recall_disabled"}, {"tier": "off"}
        if not query.strip():
            return {**empty, "reason": "no_query"}, {"tier": "t0"}
        settled = self._settled_denial(session_id)
        if settled is not None:
            # This fast denial intentionally avoids the expensive owner read.
            # It must still nudge recovery of a prior budget refusal; otherwise
            # the later proof-based wake is unreachable for the affected case.
            if (settled.get('state') == 'GAP' and settled.get('reason') == 'owner_export_incomplete_byte_budget'
                    and settled.get('trust_epoch_id') == self.epoch['epoch_id']):
                self._wake_capture(session_id)
            return {**empty, "status": "unavailable", "reason": settled.get('reason') or 'capture_not_current',
                    "admission_state": settled['state']}, {"tier": "admission"}
        if mode == 'auto' and isinstance(owner, SessionAffineOwner) and owner.oversize(session_id):
            return {**empty, "status": "unavailable", "reason": "owner_snapshot_over_budget"}, {"tier": "admission"}
        if mode == 'auto' and combined and r.get('auto_code_deadline_seconds', .85) == 0:
            fast = self._committed_recall(body, empty, deadline, mark)
            if fast is not None:
                return fast
        if mode == 'auto' and isinstance(owner, SessionAffineOwner) and self._warming_cold(session_id, directory):
            # A large session with no verified fold yet (bridge restart): its ~25 s first read cannot fit a 1.4 s recall;
            # waiting for it only blocked the turn for the whole budget (13 deadlines after the 10-21 go-live). The read
            # runs in the background; this recall answers at once.
            self._wake_capture(session_id)
            return {**empty, "status": "unavailable", "reason": "owner_snapshot_warming"}, {"tier": "admission"}
        try:
            with stage("lineage_resolution"):
                if trace:
                    # A membership test, not _cached_fold: looking must not refresh the cache's LRU order.
                    reader = owner.reader_for(session_id) if hasattr(type(owner), 'reader_for') else owner
                    trace.set(fold_cached=session_id in (getattr(reader, '_journal_cache', None) or {}),
                              warming=bool(self.__dict__.get('_warming')),
                              reader='heavy' if reader is not owner and reader is not getattr(owner, '_primary', owner) else 'primary')
                if combined:
                    scope, material = owner.scope_snapshot(self.cfg['account_id'], directory, session_id)
                else:
                    scope = self._scope(directory, session_id)
            if trace:
                trace.set(fold_cache=dict(getattr(getattr(self, 'owner', None), 'fold_cache_stats', None) or {}))
        except Exception:
            # A read cut by the recall's deadline (bound_owner_reads) is the deadline, not a scope failure; the read
            # itself is finished in the background so the next recall finds the reader's caches warm.
            if time.monotonic() >= deadline:
                self._warm_later(session_id, directory)
            checkpoint()
            return {**empty, "status": "unavailable", "reason": "owner_scope_unavailable"}, {"tier": "admission"}
        with stage("proof_verification"):
            proof = self._proof(session_id,directory,scope,snapshot=material) if combined else self._proof(session_id,directory,scope)
        if isinstance(getattr(self, 'last_proof', None), dict):
            self.last_proof['allowed' if proof.get('allowed') else str(proof.get('state') or 'denied')] = time.time()
        if trace:
            trace.set(admission_state=proof.get('state'))
        mark('prelude')
        checkpoint()
        if mode == 'auto' and isinstance(material, dict):
            # A short message names no topic (2026-10-24: "continue", "ok" and their Chinese equivalents are a large
            # share of turns): the session's previous user messages, already in this verified snapshot, supply it.
            # The extended text passes the same privacy check as any query; if that excludes it, the original stands.
            try:
                extended = extend_short_query(query, material.get('message_rows') or [])
                if extended != query and not self.router.plan(extended, mode)[0]:
                    query = extended
                    if trace:
                        trace.set(query_extended=True)
            except Exception:
                pass
        # Recall pipelining (2026-10-19): the code provider needs the verified scope and directory, not the admitted
        # revision. Started after a full admission wait it had ~0.3 s of its 0.5-0.7 s run and was abandoned (13 of
        # 73 automatic recalls on 2026-10-19). It starts here for a session admitted now or at an earlier revision
        # (scope and privacy epoch verified there); frame() uses its result only after admission succeeds, with the
        # same validation, and an unused one is discarded.
        prestarted = None
        if mode == 'auto' and (proof.get('allowed') or self._lagging_admitted(session_id, proof)):
            try:
                prestarted = self.router.prestart_code(scope, query, mode=mode, budget=budget, code_root=directory,
                                                       binding=binding, deadline=deadline - .25 - .12)
            except Exception:
                prestarted = None
        # Turn-start snapshot (turn_start.py, 2026-10-19): a session behind its owner only by content committed after
        # the capture cursor (normally the current turn's own message, output and tool results, which the model already
        # has) is admitted at the committed revision instead of waiting for capture. Capture is still woken so the next
        # turn sees this one. Anything else (deletion, privacy, gap, broken chain) keeps the bounded wait below.
        turn_start = None
        # A prior byte-budget refusal can outlive a now-readable owner snapshot.
        # Recall stays fenced, but must ask the existing capture scheduler to
        # retry this waiting session instead of leaving it behind a cold sweep.
        if (not proof['allowed'] and proof.get('state') == 'GAP'
                and proof.get('reason') == 'owner_export_incomplete_byte_budget'):
            self._wake_capture(session_id)
        if not proof['allowed'] and proof.get('state') == 'LAGGING':
            self._wake_capture(session_id)
            if getattr(self, 'epoch', None):
                with stage("turn_start"):
                    attempt = self._turn_start(session_id, scope, snapshot=material)
                if trace:
                    trace.set(turn_start={k: attempt.get(k) for k in ('allowed', 'reason', 'as_of_journal_revision',
                              'owner_journal_revision', 'delta', 'behind_turns') if k in attempt})
                if attempt.get('allowed'):
                    proof = turn_start = attempt
        # Only the separate capture writer can advance canonical admission.
        # Give its next cycle a bounded chance to catch up with the inbox/step
        # mutations that occur immediately before the native context hook.
        # GAP, quarantine and unavailable never enter this wait or the router.
        wait_ms = r.get('owner_capture_wait_ms', 650)
        if type(wait_ms) is not int or not 0 <= wait_ms <= 750:
            raise ValueError('invalid_owner_capture_wait')
        if mode != 'auto':
            # An explicit tool call often runs beside parallel tools whose results
            # land mid-call; capture then needs a few cycles. Manual/deep calls have
            # a ~28 s deadline, so they may wait longer than the 1.4 s auto path.
            wait_ms = r.get('manual_owner_capture_wait_ms', 5000)
            if type(wait_ms) is not int or not 0 <= wait_ms <= 10000:
                raise ValueError('invalid_owner_capture_wait')
        wait_until = time.monotonic() + wait_ms / 1000
        with stage("admission_wait") as waited:
            polls = 0
            while not proof['allowed'] and proof.get('state') == 'LAGGING' and time.monotonic() < wait_until:
                checkpoint()
                time.sleep(min(.025, max(0, wait_until-time.monotonic())))
                proof = self._proof(session_id,directory,scope)
                polls += 1
                checkpoint()
            if waited is not None:
                waited["polls"] = polls
        if trace:
            trace.set(admission_state=proof.get('state'))
        mark('admitted')
        if not proof["allowed"]:
            if trace and prestarted:
                trace.set(code_prestart='unused')
            return {**empty, "status": "empty" if proof.get("status") == "excluded" else "unavailable",
                    "reason": proof["reason"],"admission_state":proof.get('state')}, {"tier": "admission"}
        if getattr(self,'epoch',None):
            binding.update(trust_epoch_id=self.epoch['epoch_id'],owner_revision=proof['owner_revision'],
                           admission_state='CURRENT',privacy_policy=self.epoch['privacy_policy'])
            if turn_start is not None:
                # The frame is memory as committed at the cursor; the turn's own content is not in it (the model has it).
                binding.update(snapshot='turn_start', as_of_journal_revision=turn_start['as_of_journal_revision'],
                               **({'behind_turns': turn_start['behind_turns']} if turn_start['behind_turns'] else {}))
        # Full scope is recomputed on each request; branch/dirty changes invalidate evidence naturally.
        # Reserve time for exact serialized-frame accounting and fresh final
        # owner/source/scope observations. Expiry withdraws the complete frame.
        # Measured in production (195 automatic recalls): p99 95 ms, max 100 ms.
        final_reserve=.25 if mode=='auto' else 1.0
        checkpoint()
        provider_budget=max(0,deadline-time.monotonic()-final_reserve-.12)
        if trace:
            trace.set(provider_budget_ms=round(provider_budget*1000))
        with stage("retrieval"):
            frame, metrics = self.router.frame(scope, query, mode=mode, model=body.get("model"), budget=budget,
                                               page=page, as_of=body.get("as_of"), code_root=directory, binding=binding,
                                               provider_budget_s=provider_budget,deadline=deadline-final_reserve,
                                               prestarted=prestarted)
        mark('routed')
        with stage("source_revalidation"):
            checkpoint()
            # The final scope observation comes first (2026-10-20). It reads the session's owner snapshot; the
            # turn-start re-check or exact proof just after it then reuses that verified snapshot (bridge
            # reuse_verified_snapshots: same owner probe) instead of reading again. In the old order the scope came
            # last, and an active session that had moved in between was read twice (p50 527 ms of a 1.4 s recall on
            # 2026-10-20). Every check below still runs on owner state read after retrieval, and each fails closed.
            fence_started = time.monotonic()
            final_material = None
            try:
                if combined:
                    final_scope, final_material = owner.scope_snapshot(self.cfg['account_id'], directory, session_id)
                else:
                    final_scope = self._scope(directory,session_id)
            except Exception:
                checkpoint()
                return {**empty, "status": "unavailable", "reason": "owner_scope_unavailable"}, {"tier": "admission"}
            if (not combined and self.session_directory(session_id) != directory) or final_scope != scope:
                raise PermissionError("scope_changed_during_retrieval")
            fence_scoped = time.monotonic()
            checkpoint()
            # A turn-start frame is re-checked below from its own cursor; the exact proof would only repeat an owner read.
            after = (self._proof(session_id,directory,scope,snapshot=final_material) if combined else self._proof(session_id,directory,scope)) if turn_start is None else None
            checkpoint()
            if turn_start is not None:
                # The same check from the same cursor: a deletion, privacy change or gap during retrieval withdraws.
                again = self._turn_start(session_id, scope, cursor=turn_start['cursor'], identity=turn_start['identity'],
                                         snapshot=final_material)
                checkpoint()
                if trace:
                    trace.set(turn_start_recheck=again.get('reason'))
                if not again.get('allowed'):
                    return {**empty, "status": "unavailable", "reason": "owner_or_privacy_changed_during_retrieval",
                            "admission_state": again.get('state')}, {"tier": "admission"}
            elif mode != 'auto' and getattr(self,'epoch',None) and body.get("as_of") is None:
                # A manual code query takes seconds while the calling session keeps
                # appending (parallel tools, step frames). Let capture admit the new
                # revision, then keep the frame only if every session-derived source
                # is still the same live, untombstoned record at that revision. The
                # binding keeps the revision retrieval was admitted at (it is counted
                # in the exact frame budget).
                settle_until = min(time.monotonic() + wait_ms / 1000, deadline - final_reserve)
                while not after['allowed'] and after.get('state') == 'LAGGING' and time.monotonic() < settle_until:
                    checkpoint()
                    time.sleep(min(.025, max(0, settle_until-time.monotonic())))
                    after = self._proof(session_id,directory,scope)
                    checkpoint()
                if after['allowed'] and after.get('owner_revision') != proof.get('owner_revision') and self._sources_unchanged(frame):
                    proof = after
            if turn_start is None and (not after["allowed"] or (getattr(self,'epoch',None) and after.get('owner_revision')!=proof.get('owner_revision'))):
                return {**empty, "status": "unavailable", "reason": "owner_or_privacy_changed_during_retrieval"}, {"tier": "admission"}
            if getattr(self,'epoch',None):
                others = {source.get('session') for source in frame.get('sources',[]) if source.get('session')}
                if turn_start is not None:
                    others.discard(session_id)
                checkpoint()
                fenced = self._unchanged_sources(others - {session_id}, scope)
                if trace and others:
                    trace.set(source_fence={'sessions': len(others), 'probe_unchanged': len(fenced)})
                for sid in others:
                    if sid in fenced:
                        continue
                    checkpoint()
                    source_proof=self._proof(sid,directory,scope)
                    if not source_proof['allowed'] and source_proof.get('state') == 'LAGGING':
                        # Another active session: its committed snapshot counts under the same rules.
                        source_proof=self._turn_start(sid,scope)
                    checkpoint()
                    if not source_proof['allowed']:
                        return {**empty,'status':'unavailable','reason':'source_owner_not_current',
                                'admission_state':source_proof.get('state')},{'tier':'admission'}
            if trace:
                trace.set(revalidation_ms={'scope': round((fence_scoped - fence_started) * 1000),
                                           'owner_and_sources': round((time.monotonic() - fence_scoped) * 1000)})
        mark('final')
        checkpoint()
        return frame, metrics

    def _committed_recall(self, body, empty, deadline, mark):
        """Recall an unchanged, already verified session without replaying its complete journal.

        This is the existing committed-source fence applied to the caller too: CURRENT capture in this
        epoch, exact native probe before AND after retrieval, fresh owner filesystem-scope validation,
        every captured ancestor and no later tombstones. A changed or missing proof keeps the full reader path.
        Active code retrieval uses that path as well. No TTL or successful health check grants admission.
        """
        from .scope import Scope
        from .recall_trace import current
        sid, directory = body['session_id'], body['directory']
        try:
            captured = self.store.admission(sid)
            session = self.store.session(sid)
            if not captured or not session or session.get('directory') != directory:
                return None
            scope = Scope(**captured['scope'])
            if scope.account_id != self.cfg['account_id'] or sid not in self._unchanged_sources({sid}, scope):
                return None
            revision = captured['owner_revision']
        except Exception:
            return None
        trace = current()
        if trace:
            trace.set(admission_state='CURRENT', committed_probe_recall=True)
        mark('prelude'); mark('admitted')
        query = body['query']
        # Only captured, hash-verified user statements can extend a short query on this path.
        if len(terms(query)) < 3:
            rows = self.store.q("SELECT evidence_id FROM evidence WHERE session_id=? AND evidence_class='USER_STATEMENT' "
                                "ORDER BY event_time DESC LIMIT 3", (sid,))
            records = self.store.get_many([r[0] for r in rows])
            messages = [{'type': 'user', 'seq': len(rows)-i, 'data': {'text': records[r[0]]['content']}}
                        for i, r in enumerate(rows) if r[0] in records and self.store.record_trusted(records[r[0]])]
            extended = extend_short_query(query, messages)
            if not self.router.plan(extended, 'auto')[0]:
                query = extended
        binding = {**empty['binding'], 'trust_epoch_id': self.epoch['epoch_id'], 'owner_revision': revision,
                   'admission_state': 'CURRENT', 'privacy_policy': self.epoch['privacy_policy']}
        frame, metrics = self.router.frame(scope, query, mode='auto', model=body.get('model'), budget=body.get('budget'),
            page=body.get('page', 0), as_of=body.get('as_of'), code_root=directory, binding=binding,
            provider_budget_s=max(0, deadline-time.monotonic()-.37), deadline=deadline-.25)
        mark('routed')
        sessions = {sid} | {s['session'] for s in frame.get('sources', []) if s.get('session')}
        fenced = self._unchanged_sources(sessions, scope)
        if sid not in fenced or self.store.admission(sid).get('owner_revision') != revision:
            return {**empty, 'status': 'unavailable', 'reason': 'owner_or_privacy_changed_during_retrieval'}, {'tier': 'admission'}
        for source_sid in sessions - fenced:
            proof = self._proof(source_sid, directory, scope)
            if not proof['allowed'] and proof.get('state') == 'LAGGING':
                proof = self._turn_start(source_sid, scope)
            if not proof['allowed']:
                return {**empty, 'status': 'unavailable', 'reason': 'source_owner_not_current'}, {'tier': 'admission'}
        if not self._sources_unchanged(frame):
            return {**empty, 'status': 'unavailable', 'reason': 'source_changed_during_retrieval'}, {'tier': 'admission'}
        if time.monotonic() >= deadline:
            raise TimeoutError('recall_deadline')
        self.last_proof['allowed'] = time.time()
        mark('final')
        return frame, metrics

    def _sources_unchanged(self,frame):
        """Every non-code source is the identical stored record, live now and untombstoned."""
        refs=[s for s in frame.get('sources',[]) if s.get('class')!='CURRENT_SOURCE']
        try:records=self.store.get_many([s['id'] for s in refs])
        except Exception:return False
        dead=self.store.tombstoned([s['id'] for s in refs]+[f"session:{s['session']}" for s in refs if s.get('session')])
        now=time.time()
        for s in refs:
            r=records.get(s['id'])
            if (r is None or s['id'] in dead or f"session:{s.get('session')}" in dead
                    or ('content_hash' in s and r.get('content_hash')!=s['content_hash'])
                    or r.get('source_hash')!=s.get('source_hash')
                    or not self.store.live_at(s['id'],now)):
                return False
        return True

    def warm_caches(self, limit=16):
        """Warm the owner replay caches and Hindsight once after start.

        A cold owner snapshot of a long session (~0.4 s against ~35 ms warm),
        and Hindsight's first recall after its own restart (model loading,
        seconds against a 0.45 s recall timeout), otherwise consume the first
        automatic recalls' budget. Failures are left to the request path.
        """
        rows=self.store.q("SELECT session_id,scope_json FROM admission WHERE state='CURRENT' ORDER BY updated_at DESC LIMIT ?",(limit,))
        if self.owner:
            warm_until=time.monotonic()+WARM_CACHE_TOTAL_S
            for sid,_ in rows:
                if time.monotonic()>=warm_until:break
                # Each session gets a bounded read (2026-10-20): unbounded, this loop held the reader lock for over 100 s
                # after a restart (cold reads of large sessions on a busy owner), and every recall in that time waited
                # for it until its deadline (51 of 72 in one benchmark). A session that does not fit is marked heavy:
                # its own recalls then read on the heavy-tree reader and warm it there (SessionAffineOwner).
                try:
                    # No cold export of a large session at start: its own recall warms it on the second reader. One
                    # with a verified-fold checkpoint is restored in the background instead (fold_checkpoint): the
                    # restore plus the journal since, not a cold read.
                    if isinstance(self.owner,SessionAffineOwner) and self.owner.is_heavy(sid):
                        store=getattr(self.owner.reader_for(sid),'checkpoints',None)
                        if store is not None and store._path(sid).exists():
                            self._warm_later(sid,self.owner.session_directory(sid))
                        continue
                except Exception:continue
                previous=getattr(_recall_deadline,'at',None)
                _recall_deadline.at=time.monotonic()+WARM_CACHE_READ_S
                try:
                    from .sources.owner import SUMMARY
                    snapshot=self.owner.snapshot(sid,SUMMARY)
                    if getattr(self,'epoch',None):
                        # The turn-start check judges the session's privacy material through a memo: 0.7 s cold for
                        # a 4 MB session, 35 ms warm. Fill it here rather than in a recall's 1.4 s (keyed as the recall
                        # keys it: cached rows by their reader identity, see turn_start.judge_inputs).
                        from .turn_start import judge_inputs
                        for _ in judge_inputs(self.owner,self._turn_privacy_judge(),sid,snapshot.get('privacy_inputs') or []):pass
                except Exception:pass
                finally:
                    _recall_deadline.at=previous
            _trim_heap()
        if not rows:return
        from .deliver import bank_id, bank_path
        bank=bank_id(self.cfg['hindsight']['service_instance_id'],json.loads(rows[0][1]),'episodes',
                     self.cfg['hindsight'].get('privacy_epoch',2),trust_epoch_id=self.epoch['epoch_id'] if self.epoch else None)
        body={'query':'engineering memory warm-up','max_tokens':256,'budget':'mid','types':['world','experience'],
              'include':{'entities':None},'trace':False}
        for _ in range(12):
            try:
                self.hs.request('POST',bank_path(bank,'/memories/recall'),body,timeout=30,allow=(200,404))
                return
            except Exception:time.sleep(5)

    def _lagging_admitted(self, sid, proof):
        """LAGGING behind a revision capture already admitted: scope and privacy epoch were verified there."""
        if proof.get('state') != 'LAGGING' or not getattr(self, 'epoch', None):
            return False
        try:
            captured = self.store.admission(sid)
        except Exception:
            return False
        return bool(captured) and captured.get('state') == 'CURRENT'

    def _turn_start(self, sid, scope, *, cursor=None, identity=None, snapshot=None):
        """turn_start.admission, failing closed: if the check itself cannot run, the session is simply not admitted
        this way (the caller keeps the old bounded wait, or withdraws a frame it already built)."""
        try:
            return self._turn_start_check(sid, scope, cursor=cursor, identity=identity, snapshot=snapshot)
        except Exception as exc:
            return {'allowed': False, 'state': 'LAGGING', 'reason': 'turn_start_unavailable:' + type(exc).__name__}

    def _turn_start_check(self, sid, scope, *, cursor=None, identity=None, snapshot=None):
        from .turn_start import admission
        return admission(self.owner, self.store, self._turn_privacy_judge(), sid, scope, self.epoch, cursor=cursor, identity=identity,
                         snapshot=snapshot)

    def _turn_privacy_judge(self):
        """Capture's own privacy judgment (coordinator.privacy_of, the same redaction policy) with the turn-start memo.
        It does not depend on the key, which only names redaction markers, so the bridge never reads or creates
        capture's key file."""
        if getattr(self, '_turn_privacy', None) is None:
            from .privacy import Redactor
            from .turn_start import Privacy
            self._turn_privacy = Privacy(Redactor(os.urandom(32)))
        return self._turn_privacy

    def _wake_capture(self, sid):
        """Ask capture to sync this session next (advisory; see wake.py)."""
        try:
            from .wake import send
            send(C.state_path(self.cfg, 'capture-wake.sock'), sid)
        except Exception:
            pass

    def _warming_cold(self, sid, directory):
        """Whether ``sid`` is a large session with neither a verified fold in memory nor a checkpoint to restore it
        from, and its background read is now running or queued (a session whose warm read is refused keeps the
        normal path)."""
        owner = getattr(self, 'owner', None)
        try:
            if not owner.is_heavy(sid) or owner.warm(sid):
                return False
            store = getattr(owner.reader_for(sid), 'checkpoints', None)
            if store is not None and store._path(sid).exists():
                return False
        except Exception:
            return False
        self._warm_later(sid, directory)
        return self.__dict__.get('_warming') == sid or sid in (self.__dict__.get('_warm_pending') or {})

    def _warm_later(self, sid, directory):
        """Finish, outside any recall, the scope read a recall's deadline cut short (2026-10-20).

        The reader verifies a session's owner journal once and then reads only what is new (its fold cache and the
        verified-snapshot reuse). Before bound_owner_reads, a read that outlived its recall still completed and left
        that cache warm; cut at the deadline it never completed, so a large active session was read cold on every
        recall and never admitted (session 165529c1 on 2026-10-20: scope read p50 265 ms before, 1.8 s after, 22 of
        26 recalls cut). One background read at a time holds no admission slot. Its independent 90-second total budget
        permits a cold material request to use the existing 27-second socket cap (a measured 18.5-second request
        never finished under the reader default of 8 seconds). Foreground budgets stay unchanged; the outcome
        only warms caches and is otherwise discarded.
        """
        owner = getattr(self, 'owner', None)
        if isinstance(owner, SessionAffineOwner):
            if owner.failed_scope(sid) is not None:
                return  # its scope read fails for its own state: a warm read would only repeat the export
            if not owner.is_heavy(sid):
                return  # a small session needs no warm read, and one would block the first reader
            if owner.warm(sid):
                return  # already warm: a recall cut while it waited for the last warm read re-queued it (2026-10-20)
        lock = self.__dict__.setdefault('_warm_lock', threading.Lock())
        with lock:
            pending = self.__dict__.setdefault('_warm_pending', {})
            if self.__dict__.get('_warming'):
                # One warm read at a time; the most recently cut sessions follow it (at most 8).
                pending.pop(sid, None); pending[sid] = directory
                while len(pending) > 8:
                    pending.pop(next(iter(pending)))
                return
            pending.pop(sid, None)
            self._warming = sid

        def run():
            from .recall_trace import digest
            if isinstance(owner, SessionAffineOwner) and owner.warm(sid):
                with lock:
                    self._warming = None
                    queued = self._warm_pending.popitem() if self._warm_pending else None
                if queued:
                    self._warm_later(*queued)
                return
            previous = getattr(_recall_deadline, 'at', None)
            started, outcome = time.monotonic(), 'ok'
            _recall_deadline.at = started + 90
            try:
                self._scope(directory, sid)
                if getattr(self, 'epoch', None):
                    # The turn-start privacy judgement of a long ACP history is seconds cold (6 s for 584 captures):
                    # fill its memo here too, not in the next recall's 1.4 s.
                    from .sources.owner import SUMMARY
                    from .turn_start import judge_inputs
                    snapshot = self.owner.snapshot(sid, SUMMARY)
                    for _ in judge_inputs(self.owner, self._turn_privacy_judge(), sid, snapshot.get('privacy_inputs') or []):
                        pass
            except Exception as exc:
                outcome = type(exc).__name__
            finally:
                _recall_deadline.at = previous
                with lock:
                    self._warming = None
                    queued = self._warm_pending.popitem() if self._warm_pending else None
                try:
                    self.traces.event({'event': 'owner_scope_warm', 'session': digest(sid), 'outcome': outcome,
                                       'ms': round((time.monotonic() - started) * 1000)})
                except Exception:
                    pass
                if queued:
                    self._warm_later(*queued)
                else:
                    _trim_heap()

        threading.Thread(target=run, name='owner-scope-warm', daemon=True).start()

    def _settled_denial(self, sid):
        """The recall a captured GAP, QUARANTINED or UNAVAILABLE admission decides, answered without an owner read.

        For such a session admission.evaluate returns the captured state (or an earlier owner-side denial), the
        turn-start snapshot needs a CURRENT commit, and the bounded wait is for LAGGING only: the recall could only
        end unavailable. It still read the session's whole owner snapshot first, which for the long sessions that
        are GAP is exactly the read that fails: 5.8 s median, up to 10 s, on 2026-10-20. Only capture changes a
        captured state; LAGGING (capture behind) and sessions not captured yet keep the full path.
        """
        store = getattr(self, 'store', None)
        if not getattr(self, 'epoch', None) or store is None:
            return None
        captured = store.admission(sid)
        return captured if captured is not None and captured.get('state') in ('GAP', 'QUARANTINED', 'UNAVAILABLE') else None

    def _unchanged_sources(self, sids, scope):
        """Sessions among ``sids`` whose owner state is exactly what capture committed CURRENT for this scope.

        A source from another session needs proof that it is still admitted. The exact proof reads that session's
        whole owner snapshot (2-68 MB, cold, per source; the 2.8 s p90 of source revalidation). Capture itself keeps
        a CURRENT session without replaying it when the owner probe read before its committed snapshot is unchanged
        and no tombstone is newer than the commit (coordinator._unchanged); capture stores that probe with the cursor
        (including its captured ancestors). This applies the same test with one batched probe request for every candidate.
        The scope is the recalling session's, attested fresh at the start of this recall and re-checked at its end,
        and must equal the captured one, so a branch or worktree change cannot pass. Anything else (no stored probe,
        incomplete ancestry, another state, a probe failure or difference) keeps the exact proof.
        """
        from .coordinator import _probe_digest, _probe_row
        owner = getattr(self, 'owner', None)
        if not sids or not getattr(owner, 'remote', False) or not getattr(self, 'epoch', None):
            return set()
        wanted = scope.as_dict() if hasattr(scope, 'as_dict') else scope
        candidates = {}
        for sid in sids:
            if not isinstance(sid, str) or not re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid):
                continue
            captured = self.store.admission(sid)
            cursor, state = self.store.stream('owner:' + sid)
            if (captured and cursor and captured.get('state') == 'CURRENT' and captured.get('privacy_epoch') == 2
                    and captured.get('trust_epoch_id') == self.epoch['epoch_id'] and captured.get('scope') == wanted
                    and state.get('epoch_id') == self.epoch['epoch_id'] and isinstance(state.get('owner_probe'), str)
                    and isinstance(state.get('ancestors'), list)):
                group = [sid, *state['ancestors']]
                if (len(group) <= 33 and all(isinstance(member, str) and re.fullmatch(r'ses_[A-Za-z0-9_-]+', member) for member in group)
                        and len(set(group)) == len(group)):
                    candidates[sid] = (captured['updated_at'], state['owner_probe'], group)
        if not candidates:
            return set()
        wanted_ids = sorted({member for _, _, group in candidates.values() for member in group})
        if len(wanted_ids) > 256:
            return set()
        try:
            with owner._remote_lock:
                value, _ = owner._request('/api/experimental/owner/probe',
                                          {'owner_id': owner.owner_id, 'session_ids': wanted_ids})
                if value.get('schema') != 'opencode-owner-probe/v1' or not isinstance(value.get('sessions'), list):
                    return set()
                owner._check(value.get('owner'))
            items = {item['session_id']: item for item in value['sessions'] if isinstance(item, dict)}
            if len(value['sessions']) != len(wanted_ids) or len(items) != len(wanted_ids) or set(items) != set(wanted_ids):
                return set()
            unchanged = set()
            for sid, (committed_at, probe, group) in candidates.items():
                if any(items[member].get('scope_current') is not True
                       or not isinstance(items[member].get('session'), dict)
                       or items[member]['session'].get('id') != member for member in group):
                    continue
                newest = self.store.newest_tombstone(group)
                if _probe_digest([_probe_row(items[member]) for member in group]) == probe and (newest is None or newest < committed_at):
                    unchanged.add(sid)
            return unchanged
        except Exception:
            return set()

    def _proof(self,sid,directory,scope,*,snapshot=None):
        if snapshot is not None:
            from .admission import evaluate
            return evaluate(snapshot,self.store.admission(sid),scope,trusted_epoch=self.epoch)
        if not getattr(self,'epoch',None):return privacy_allowed(self.api,self.store,sid,directory)
        from .coordinator import owner_admission
        return owner_admission(self.owner,self.store,sid,scope,self.epoch)

    def health(self, files, hindsight_ok, now=None):
        """Current state from fresh, recent evidence only (memory audit 2026-10-18 P2): lifetime counters stay
        telemetry. A component whose status file is older than its TTL is STALE_EXPIRED, never AVAILABLE."""
        from .recall_trace import recent_health
        now = time.time() if now is None else now
        ttl = 120
        components = {}
        for name in ("capture", "deliver", "bridge"):
            updated = (files.get(name) or {}).get("updated_at")
            age = None if updated is None else round(now - updated, 1)
            components[name] = {"updated_at": updated, "age_s": age,
                                "state": "STALE_EXPIRED" if age is None or age > ttl else "FRESH"}
        stats = (files.get("deliver") or {}).get("stats") or {}
        components["deliver"].update({k: stats.get(k) for k in ("pending", "inflight", "retry", "quarantined", "deadletter") if k in stats})
        admission = {row[0]: row[1] for row in self.store.q("SELECT state,count(*) FROM admission GROUP BY state")}
        components["capture"]["admission"] = admission
        allowed_at = self.last_proof.get("allowed")
        components["owner"] = {"last_allowed_proof_at": allowed_at, "age_s": None if allowed_at is None else round(now - allowed_at, 1),
                               "latest_outcomes": {k: round(now - v, 1) for k, v in self.last_proof.items()}}
        components["hindsight"] = {"state": "HEALTHY" if hindsight_ok else "UNAVAILABLE"}
        recall = recent_health(list(self.traces.recent), now=now)
        components["recall"] = recall
        components["injection"] = {"state": "NOT_OBSERVED_HERE", "note": "the plugin confirms provider injection"}
        state = recall["state"]
        if not hindsight_ok:
            state = "UNAVAILABLE"
        elif state in ("HEALTHY", "RECOVERING") and any(components[c]["state"] == "STALE_EXPIRED" for c in ("capture", "deliver")):
            state = "DEGRADED"
        return {"state": state, "sampled_at": round(now, 3), "expires_at": round(now + 60, 3), "components": components,
                "gaps": admission.get("GAP", 0), "lifetime": "see bridge (telemetry, not state)"}

    def status(self):
        from .engine_status import collect as engine_status
        files = {}
        sdir = C.state_path(self.cfg, "status", "x").parent
        for f in sdir.glob("*.json"):
            try:
                files[f.stem] = json.loads(f.read_text())
            except ValueError:
                pass
        ok, _ = self.hs.health()
        counts = self.__dict__.get('_canonical_counts')
        if counts is None:
            # Read on every request, the store-wide counts cost 286 MB of store.db pages and 190 ms (2026-11-08); as in
            # capture's status file they are read at most once a minute, and canonical_at says when.
            from .cli import _counts_every
            counts = self._canonical_counts = _counts_every(self.store)
        canonical, counted_at = counts()
        return {"bridge": self.metrics.snapshot(), "hindsight_healthy": ok, "components": files,
                "health": self.health(files, ok),
                'consolidation':engine_status(self.cfg,self.store,self.hs),
                "auto_recall_directories": self.cfg["retrieval"].get("auto_recall_directories"),
                'trusted_epoch':getattr(self,'epoch',None),'canonical':canonical,'canonical_at':counted_at,
                'code':self.code.status() if self.code is not None and hasattr(self.code,'status') else {'state':'UNAVAILABLE'},
                'sop':self.sop.ledger.summary() if self.sop is not None else {'state':'UNAVAILABLE','execution_authority':False},
                'admission_states':{row[0]:row[1] for row in self.store.q('SELECT state,count(*) FROM admission GROUP BY state')}}


RECALL_MODES = ("auto", "manual", "deep")


def recall_journal_line(rid, body, mode, status, metrics, ms):
    """The journal's line for one recall: ids, digests, counts and the router's own labels, never the request's words. Each field is
    checked here, whatever a metric holds: metrics["intents"] once carried an exact lookup, its query term with it, and that term reached
    the journal 305 times in 45 h (2026-11-10 audit). Intents are kept only as the router's intent names, a mode only as a known one."""
    from .recall_trace import digest
    trace, intents = metrics.get("trace"), metrics.get("intents")
    return {"event": "recall", "rid": rid, "trace_id": getattr(trace, "trace_id", None),
            "session": digest(body.get("session_id")) if isinstance(body, dict) else None, "mode": mode if mode in RECALL_MODES else "invalid",
            "status": status, "tier": metrics.get("tier"),
            "intents": [i for i in intents if isinstance(i, str) and i in INTENT_NAMES] if isinstance(intents, list) else None, "ms": ms,
            "frame_tokens": metrics.get("frame_tokens"), "sources": metrics.get("sources"), "cached": metrics.get("cached", False),
            "phases": metrics.get("phases")}


def serve(cfg):
    b = Bridge(cfg)
    memtrim.report_on_signal(lambda: {"bridge": b})
    if isinstance(b.owner, SessionAffineOwner):
        def sweep():
            while True:
                time.sleep(SWEEP_S)
                try:
                    b.owner.sweep()
                except Exception as exc:
                    log.warning(json.dumps({"event": "sweep_failed", "error": type(exc).__name__}))
        threading.Thread(target=sweep, name='idle-sweep', daemon=True).start()
    threading.Thread(target=b.warm_caches, name='cache-warmup', daemon=True).start()
    bc = cfg["bridge"]

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def reply(self, code, value):
            raw = json.dumps(value, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def authed(self):
            return hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + b.key)

        def do_GET(self):
            if self.path == "/healthz":
                return self.reply(200, {"ok": True})
            if not self.authed():
                return self.reply(401, {"error": "auth_required"})
            if self.path == "/status":
                return self.reply(200, b.status())
            return self.reply(404, {"error": "not_found"})

        def do_POST(self):
            if not self.authed():
                return self.reply(401, {"error": "auth_required"})
            if self.path == "/core":
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if not 0 < n <= 65536:
                        raise ValueError("invalid_content_length")
                    return self.reply(200, b.core(json.loads(self.rfile.read(n))))
                except Exception as exc:
                    return self.reply(200, {"text": "", "error": type(exc).__name__})
            if self.path != "/recall":
                return self.reply(404, {"error": "not_found"})
            rid = uuid.uuid4().hex[:12]
            t0 = time.monotonic()
            body = None
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self.reply(400, {"error": "invalid_content_length"})
            if not 0 < n <= 64000:
                return self.reply(413, {"error": "bounded_request_required"})
            if not b.admission.acquire(blocking=False):
                # Both admission slots taken: the plugin reports bridge_http_503. Recorded so it is counted (2026-10-20).
                b.traces.event({"event": "memory_busy"})
                return self.reply(503, {"error": "memory_busy"})
            try:
                self.connection.settimeout(2)
                body = json.loads(self.rfile.read(n))
                frame, m = b.recall(body,started_at=t0)
                status = frame.get("status")
            except PermissionError as exc:
                b.metrics.bump("rejected_scope")
                return self.reply(403, {"error": str(exc)})
            except (ExportError, ValueError, TypeError) as exc:
                frame, m, status = {"type": "ENGINEERING_MEMORY", "status": "unavailable", "reason": type(exc).__name__}, {"tier": "?"}, "unavailable"
                # Only a code-shaped message is logged; a free-form one may quote request data.
                code = str(exc)[:80] if re.fullmatch(r"[A-Za-z0-9_:.-]{1,80}", str(exc)[:80]) else None
                log.warning(json.dumps({"event": "recall_rejected", "rid": rid, "error": type(exc).__name__, "code": code}))
            except Exception as exc:
                frame, m, status = {"type": "ENGINEERING_MEMORY", "status": "unavailable", "reason": "internal"}, {"tier": "?"}, "unavailable"
                log.warning(json.dumps({"event": "recall_error", "rid": rid, "error": type(exc).__name__}))
            finally:
                b.admission.release()
            ms = round((time.monotonic() - t0) * 1000, 1)
            # A mode the request made up is named, not repeated: it keys the status file's counters too.
            mode = (body or {}).get("mode", "auto") if isinstance(body, dict) else "auto"
            mode = mode if mode in RECALL_MODES else "invalid"
            if status != "disabled":
                b.metrics.add(mode, ms, status, m.get("tier"), m.get("frame_tokens"), frame.get('reason'))
            trace = m.get("trace")
            log.info(json.dumps(recall_journal_line(rid, body, mode, status, m, ms)))
            try:
                return self.reply(200, frame)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError) as exc:
                # The client gave up (its own deadline) before the frame arrived: the work behind it was wasted.
                b.traces.event({"event": "client_cancel", "trace_id": getattr(trace, "trace_id", None), "ms": ms,
                                "error": type(exc).__name__})

    server = ThreadingHTTPServer((bc["host"], bc["port"]), H)
    server.daemon_threads = True

    def dump():
        while True:
            time.sleep(15)
            try:
                path = C.state_path(cfg, "status", "bridge.json")
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"updated_at": time.time(), "pid": os.getpid(), **b.metrics.snapshot()}))
                os.replace(tmp, path)
            except Exception:
                pass
    threading.Thread(target=dump, daemon=True).start()
    log.info(json.dumps({"event": "bridge_ready", "bind": f"{bc['host']}:{bc['port']}"}))
    server.serve_forever()
