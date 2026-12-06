"""Bounded recovery from owner material, before privacy admission.

These functions return raw, sensitive evidence IN MEMORY. Callers must apply
privacy/lineage admission before persistence. A verified hash proves bytes and
identity, never privacy permission, historical Git scope, or independent truth.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sqlite3
import zlib
from .acp_material import FORMAT as MATERIAL_FORMAT, accept_page, unpack, resolve_capture
import threading
import time
from urllib.parse import quote

from .integrity import LARGE_OBJECT, object_fields, verified_object

HEX = re.compile(r"[a-f0-9]{64}")
MAX_BODY = 32 * 1024 * 1024
# A message body's size in bytes without loading it: octet_length reads the record header (SQLite >= 3.43), while
# length(data) counts characters by reading every body and length(CAST(data AS BLOB)) loads it too (a 124 MB session:
# 81 ms against under 1 ms, 2026-11-08). Core's owner probe sums octet_length, so a fallback probe here digests the
# same rows as the owner's.
OCTETS = "octet_length(data)" if sqlite3.sqlite_version_info >= (3, 43, 0) else "length(CAST(data AS BLOB))"


# Replayed row bytes kept in verified journal folds across all cached sessions.
JOURNAL_CACHE_BYTES = 32 * 1024 * 1024
# What a reader keeps of a session not read for this long goes, and comes back from its checkpoint or the journal: most sessions are read once and never again, and
# the folds of those were most of what capture and the bridge held (2026-11-06: 90 of capture's 134 MB of live data, on 4 recalls in half an hour).
FOLD_IDLE_S = 900.0


class OwnerExportError(ValueError):
    pass


def digest_bytes(value):
    return hashlib.sha256(value).hexdigest()


def read_bound(root, relative, *, maximum=MAX_BODY):
    """openat + O_NOFOLLOW for EVERY component; reject concurrent mutation."""
    relative = Path(relative)
    if relative.is_absolute() or not relative.parts or any(p in (".", "..") for p in relative.parts):
        raise OwnerExportError("owner_path_invalid")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in relative.parts[:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            before = os.fstat(leaf)
            if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
                raise OwnerExportError("owner_file_budget_or_type")
            with os.fdopen(os.dup(leaf), "rb") as source:
                raw = source.read(maximum + 1)
            after = os.fstat(leaf)
            if len(raw) > maximum or len(raw) != before.st_size:
                raise OwnerExportError("owner_file_budget_or_changed")
            if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise OwnerExportError("owner_file_changed")
            return raw
        finally:
            os.close(leaf)
    finally:
        os.close(fd)


def attachment(message, index, *, maximum=20 * 1024 * 1024):
    """Recover the ADMITTED representation, never today's mutable input file."""
    item = message["files"][index]
    encoded = item.get("data")
    if not isinstance(encoded, str) or len(encoded) > ((maximum + 2) // 3) * 4:
        raise OwnerExportError("attachment_budget_or_shape")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise OwnerExportError("attachment_invalid_base64") from None
    if len(raw) > maximum:
        raise OwnerExportError("attachment_budget")
    return {"kind": "native_admitted_attachment", "message_id": message["id"], "index": index,
            "sha256": digest_bytes(raw), "bytes": len(raw), "mime": item.get("mime"),
            "representation": "admitted_bytes", "content_bytes": raw,
            "independent_evidence": False, "privacy_admission_required": True}


def full_output(metadata, *, output_root, maximum=MAX_BODY):
    """Recover only a producer's hash-attested full-output file, not any path."""
    receipt = metadata.get("outputReceipt") or {}
    if not isinstance(receipt, dict):
        raise OwnerExportError("full_output_receipt_missing")
    sha = receipt.get("sha256")
    size = receipt.get("bytes")
    if receipt.get("version") != 1 or not isinstance(sha, str) or not HEX.fullmatch(sha):
        raise OwnerExportError("full_output_receipt_missing")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > maximum:
        raise OwnerExportError("full_output_receipt_budget")
    if 'shell_id' in receipt:
        shell,project,sid=receipt.get('shell_id'),receipt.get('project_id'),receipt.get('session_id')
        if (not isinstance(shell,str) or not re.fullmatch(r'sh_[A-Za-z0-9]+',shell)
                or not isinstance(project,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}',project)
                or not isinstance(sid,str) or not re.fullmatch(r'ses_[A-Za-z0-9_-]+',sid)):
            raise OwnerExportError('native_shell_output_binding_invalid')
        output_root=Path(output_root).parent/'shell'
        expected=output_root/project/(shell+'.out')
        if metadata.get('outputPath')!=str(expected):raise OwnerExportError('native_shell_output_path_invalid')
    try:
        relative = Path(metadata["outputPath"]).relative_to(Path(output_root))
    except (KeyError, TypeError, ValueError):
        raise OwnerExportError("full_output_path_outside_owner") from None
    raw = read_bound(output_root, relative, maximum=maximum)
    if len(raw) != size or digest_bytes(raw) != sha:
        raise OwnerExportError("full_output_receipt_mismatch")
    return {"kind": "native_full_output", "sha256": sha, "bytes": size, "content_bytes": raw,
            "independent_evidence": False, "privacy_admission_required": True}


def trace_event(workspace_dir, name, *, maximum=MAX_BODY):
    """Read both CAS envelope and body, preserving distinct message revisions."""
    if not re.fullmatch(r"evt_[a-f0-9]{64}\.json", name):
        raise OwnerExportError("trace_event_name_invalid")
    meta = json.loads(read_bound(workspace_dir, "state/schema.json", maximum=65536))
    event, fields = object_fields(read_bound(workspace_dir, "events/" + name, maximum=1000000).decode())
    body = "{" + ",".join(k + ":" + v for field, k, v in fields if field not in ("at", "ref")) + "}"
    if (event.get("schema") != 1 or event.get("workspaceID") != meta.get("workspaceID")
            or event.get("ref") != name[:-5] or "evt_" + digest_bytes(body.encode()) != name[:-5]):
        raise OwnerExportError("trace_envelope_integrity")
    locator = event.get("payload") or {}
    sha, size = locator.get("sha256"), locator.get("bytes")
    if not isinstance(sha, str) or not HEX.fullmatch(sha) or locator.get("ref") != "blob_" + sha:
        raise OwnerExportError("trace_payload_locator_invalid")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > maximum:
        raise OwnerExportError("trace_payload_budget")
    raw = read_bound(workspace_dir, f"blobs/{sha[:2]}/{sha}", maximum=maximum)
    if digest_bytes(raw) != sha or len(raw) != size:
        raise OwnerExportError("trace_payload_integrity")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise OwnerExportError("trace_payload_not_json") from None
    host = event.get("host") or {}
    return {"kind": "trace_cas", "source_record_id": event["ref"], "source_revision": sha,
            "event_type": event.get("type"), "event_time": event.get("at"), "payload": payload,
            "host": host, "workspace_path": meta.get("workspace"), "workspace_id": meta["workspaceID"],
            "owner_session_id": host.get("sessionID"), "canonical_message_id": host.get("messageID"),
            "caused_by": event.get("caused_by"), "bytes": size,
            "historical_git_scope": "not_attested", "privacy_admission_required": True,
            "independent_evidence": False}


def origin_edges(message):
    """Structural owner metadata only. Missing fields do not imply public origin."""
    metadata = message.get("metadata") or {}
    edges = []
    for key, kind in (("opencode_trace_mailbox", "peer_mailbox"),
                      ("opencode_trace_assignment", "peer_assignment"),
                      ("opencode.acp.review-origin", "review_origin")):
        value = metadata.get(key)
        if isinstance(value, dict):
            edges.append({"kind": kind, "owner_metadata_key": key, "value": value})
    return edges


class ACPReader:
    """Pinned owner algorithm runs in a separate read-only helper process.

    Executable/helper are trusted deployment configuration, not request inputs.
    The helper never creates an ACP runtime or commits a manifest.
    """
    def __init__(self, executable, helper, root, *, helper_sha256, maximum=MAX_BODY, executable_sha256=None):
        self.executable, self.helper, self.root = str(executable), str(helper), str(root)
        self.maximum = maximum
        self.helper_sha256 = helper_sha256
        self.executable_sha256 = executable_sha256
        self._artifact_cache = {}
        self._history_cache = {}
        self._cache_lock = threading.Lock()  # eviction iterates; request threads share this reader

    def _artifact(self, filename, expected, maximum):
        if not isinstance(expected,str) or not HEX.fullmatch(expected):
            raise OwnerExportError('acp_artifact_digest_invalid')
        p=Path(filename)
        before=p.lstat()
        identity=(before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)
        if not stat.S_ISREG(before.st_mode) or before.st_size>maximum:
            raise OwnerExportError('acp_artifact_type_or_budget')
        key=(str(p),expected)
        if self._artifact_cache.get(key)==identity:return
        raw=read_bound(p.parent,p.name,maximum=maximum)
        after=p.lstat()
        if identity!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns) or digest_bytes(raw)!=expected:
            raise OwnerExportError('acp_artifact_changed')
        self._artifact_cache[key]=identity

    def _artifacts(self):
        self._artifact(self.helper,self.helper_sha256,64*1024*1024)
        if self.executable_sha256 is not None:
            self._artifact(self.executable,self.executable_sha256,512*1024*1024)

    def _execute(self, request):
        self._artifacts()
        try:
            return subprocess.run([self.executable,self.helper],input=request,stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,timeout=20,check=False,
                env={k:v for k,v in os.environ.items() if k not in ('NODE_OPTIONS','BUN_OPTIONS')})
        finally:
            self._artifacts()

    def _history_files(self, captures):
        """Stat identities of every CAS file the helper reads for these captures."""
        latest = {c['identity']: c for c in captures}
        files = {}
        for capture in latest.values():
            base = Path(self.root) / capture['binding']['scope'] / capture['identity']
            state_path = base / 'state.json'
            try:
                raw = json.loads(state_path.read_bytes())
            except FileNotFoundError:
                files[str(state_path)] = None
                continue
            state = raw.get('state', raw) if isinstance(raw, dict) else {}
            for name in [state_path, *(base / 'sources' / f"{v['revision']}.json" for v in (state.get('sources') or {}).values())]:
                st = Path(name).lstat()
                files[str(name)] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)
        return files

    def _history_files_unchanged(self, files):
        for name, identity in files.items():
            try:
                st = Path(name).lstat()
            except FileNotFoundError:
                if identity is None: continue
                return False
            if identity != (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode):
                return False
        return True

    def verify_history(self, captures, fingerprint=None):
        """One official-algorithm subprocess validates all archived revisions
        and fences each current CAS manifest against its last owner receipt.

        A verdict is reused only for the identical request while every CAS file
        the helper read keeps its exact stat identity; any change re-verifies.
        `fingerprint` is the hash-verified journal entry digests that carry these
        captures; it identifies the request without reserializing it."""
        def build():
            request = json.dumps({'root':self.root,'history':captures,'maximum':self.maximum},
                                 ensure_ascii=False,separators=(',', ':')).encode()
            if len(request) > self.maximum * 2:
                raise OwnerExportError('acp_history_budget')
            return request
        request = None if fingerprint is not None else build()
        key = hashlib.sha256(request if request is not None else json.dumps(
            {'root':self.root,'maximum':self.maximum,'entries':list(fingerprint)}).encode()).hexdigest()
        hit = self._history_cache.get(key)
        if hit and self._history_files_unchanged(hit['files']):
            self._artifacts()  # the pinned helper and executable must still be the verified bytes
            return dict(hit['response'])
        if request is None:
            request = build()
        try:
            before = self._history_files(captures)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            before = None
        result = self._execute(request)
        if result.returncode or len(result.stdout)>65536:
            raise OwnerExportError('acp_history_unverified')
        response=json.loads(result.stdout)
        if response.get('status')!='verified':raise OwnerExportError('acp_history_unverified')
        if before is not None and self._history_files_unchanged(before):
            with self._cache_lock:
                while len(self._history_cache) >= 64:
                    self._history_cache.pop(next(iter(self._history_cache)))
                self._history_cache[key] = {'files': before, 'response': dict(response)}
        return response

    def read(self, scope, identity, source_id=None):
        if scope not in ("main", "review", "subagent") or not HEX.fullmatch(identity):
            raise OwnerExportError("acp_identity_invalid")
        request = {"scope": scope, "identity": identity, "root": self.root,
                   "source_id": source_id, "maximum": self.maximum}
        result = self._execute(json.dumps(request).encode())
        if result.returncode or len(result.stdout) > self.maximum * 2:
            raise OwnerExportError("acp_helper_unavailable")
        response = json.loads(result.stdout)
        if response.get("status") != "verified":
            raise OwnerExportError("acp_" + response.get("status", "invalid_response"))
        return response


def _json_digest(value):
    return digest_bytes(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())


def object_bytes(value):
    """Bytes the Python objects of ``value`` occupy, each shared object counted once (bridge._snapshot_bytes)."""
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


def projected_message(row):
    """Reconstruct the native API shape, preserving explicit owner row identity.

    The owner stores id/type in columns and timestamps inside data.time. Column
    timestamps are returned separately as ``owner_row``; never forge a message
    completion time from projection update time.
    """
    data = row.get("data") or {}
    if not isinstance(data, dict):
        raise OwnerExportError("message_row_data_invalid")
    return {**data, "id": row["id"], "type": row["type"], "sessionID": row["session_id"]}


class OwnerSnapshotReader:
    """Owner's bounded atomic export for fields missing from the public API.

    A single explicitly named session, owner journal, and ancestor WATERMARKS
    are read in ONE query-only SQLite transaction. No indexes are scraped and
    no schema migration, pragma tuning, VACUUM, checkpoint, or write is issued.
    Native database path is trusted operator configuration, never caller input.
    ``bindings`` is reserved for caller inventory; it cannot attest old history.
    """
    def __init__(self, database, bindings=None, *, max_rows=20000, max_bytes=64 * 1024 * 1024,
                 max_journal=20000, max_ancestors=32, epoch=None, output_root=None, acp_reader=None,runtime_guard=None):
        self.database = Path(database)
        self.bindings = bindings or {}
        self.max_rows, self.max_bytes = max_rows, max_bytes
        self.max_journal, self.max_ancestors = max_journal, max_ancestors
        self.output_root = output_root
        self.acp_reader = acp_reader
        self.runtime_guard=runtime_guard
        # Verified fold of each session's journal prefix: sid -> (cache key, _Fold) (see _snapshot_epoch).
        self._journal_cache = {}
        self._fold_used, self._fold_seen = {}, {}
        # Whether reading a fold counts as using it. Capture re-reads every session in rotation to observe its scope, which would keep all of them: for it
        # only a fold that moved is in use.
        self.read_is_use = True
        # The ancestors each session's last incremental snapshot replayed.
        self._ancestry = {}
        # Full outputs recovered under their receipts, by (sha256, bytes) (see _verified_output).
        self._verified_outputs = {}
        self._cache_lock = threading.Lock()  # eviction iterates; request threads share this reader
        self.epoch = None if epoch is None else {k: epoch[k] for k in ('epoch_id', 't0_unix_ms', 'receipt_sha256')}
        self.initial_bindings_sha256 = ((epoch or {}).get('owner') or {}).get('scope_bindings_sha256')
        if self.epoch and (not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', self.epoch['epoch_id'])
                or type(self.epoch['t0_unix_ms']) is not int or self.epoch['t0_unix_ms'] <= 0
                or not HEX.fullmatch(self.epoch['receipt_sha256'])):
            raise OwnerExportError('owner_epoch_invalid')

    def _open(self, session_ids, cursors=None):
        # Deployment-owned adapters may supply a bounded in-memory material view.
        # The ordinary local reader keeps its existing read-only file behavior; it
        # reads every session's whole journal, so ``cursors`` need no transport.
        if self.runtime_guard:self.runtime_guard.check(session_ids)
        return sqlite3.connect('file:' + quote(str(self.database.absolute()), safe='/') + '?mode=ro', uri=True, timeout=2)

    def _page_of(self, sid):
        """This page's export of a session: None when the material holds every session in full."""
        return None

    def _cached_fold(self, sid, key=None):
        with self._cache_lock:
            cached = self._journal_cache.get(sid)
            if cached is not None:
                # Least recently used goes first (2026-10-20): eviction pops the front, so a hit moves to the back. In
                # insertion order the session in active use, read every turn, was evicted by sessions read once.
                self._journal_cache[sid] = self._journal_cache.pop(sid)
                if self.read_is_use:
                    self._fold_used[sid] = time.monotonic()
        if (cached is None and getattr(self, 'checkpoints', None) is not None
                and sid not in getattr(self, '_checkpoint_skip', ())):
            # A fold kept across a restart (fold_checkpoint): only the starting point of this read, which continues
            # after its last verified entry (the owner checks that cursor) and runs every final check. It is used
            # only under the exact cache key it was verified with.
            restored = self.checkpoints.load(sid, _Fold.restore)
            if restored is not None:
                restored[1].restored = True
                with self._cache_lock:
                    cached = self._journal_cache.get(sid)
                    if cached is None:
                        cached = restored
                        size = restored[1].size()
                        if size <= JOURNAL_CACHE_BYTES:
                            while self._journal_cache and (len(self._journal_cache) >= 64 or
                                    sum(item[1].size() for item in self._journal_cache.values()) + size > JOURNAL_CACHE_BYTES):
                                self._journal_cache.pop(next(iter(self._journal_cache)))
                            self._journal_cache[sid] = restored
                            if self.read_is_use:
                                self._fold_used[sid] = time.monotonic()
                        else:
                            # A valid disk checkpoint may exceed the RAM cache.
                            # Use it for this read, retaining only its identity
                            # for a possible owner-cursor refusal and T0 retry.
                            self.__dict__.setdefault('_uncached_restored', set()).add(sid)
        if cached is None or (key is not None and cached[0] != key):
            return None
        return cached[1]

    def _drop_restored(self, *, discard=True):
        """Forget restored RAM folds; delete disk only for an explicit cursor refusal."""
        with self._cache_lock:
            dropped = set(sid for sid, (_, state) in self._journal_cache.items() if getattr(state, 'restored', False))
            dropped.update(self.__dict__.pop('_uncached_restored', set()))
            for sid in dropped:
                self._journal_cache.pop(sid, None)
        for sid in dropped:
            if discard and getattr(self, 'checkpoints', None) is not None:
                self.checkpoints.discard(sid)
        return dropped

    def forget_idle(self, seconds=FOLD_IDLE_S):
        """Drop the folds of sessions not read for ``seconds``. A read in progress keeps the one it holds."""
        before = time.monotonic() - seconds
        with self._cache_lock:
            for sid in [sid for sid in self._journal_cache if self._fold_used.get(sid, 0.0) < before]:
                self._journal_cache.pop(sid)
            for sid in [sid for sid in self._fold_used if sid not in self._journal_cache]:
                self._fold_used.pop(sid)

    def _store_fold(self, key, state):
        # Called with a fold this read just continued to the owner's head: from here it is verified, not restored.
        state.restored = False
        size = state.size()
        # Counters for the recall traces (2026-10-20 recall-deadline repair): evictions and folds too large to keep.
        stats = self.__dict__.setdefault('fold_cache_stats', {'stored': 0, 'evicted': 0, 'refused': 0, 'max_size': 0})
        with self._cache_lock:
            self.__dict__.setdefault('_uncached_restored', set()).discard(key[0])
            self._journal_cache.pop(key[0], None)
            used = lambda: sum(item[1].size() for item in self._journal_cache.values())
            if size <= JOURNAL_CACHE_BYTES:
                while self._journal_cache and (len(self._journal_cache) >= 64 or used() + size > JOURNAL_CACHE_BYTES):
                    self._journal_cache.pop(next(iter(self._journal_cache)))
                    stats['evicted'] += 1
                self._journal_cache[key[0]] = (key, state)
                if self.read_is_use or self._fold_seen.get(key[0]) != state.revision:
                    self._fold_used[key[0]] = time.monotonic()
                self._fold_seen[key[0]] = state.revision
                stats['stored'] += 1
            else:
                stats['refused'] += 1
            # Disk has its own authenticated, quota-bounded admission. Refusing
            # a large fold in RAM must not force every subsequent read to T0,
            # nor evict unrelated small folds before refusing this one.
            if getattr(self, 'checkpoints', None) is not None:
                self.checkpoints.save(key[0], key, state)
            stats['max_size'] = max(stats['max_size'], size)

    def _remember_ancestors(self, sid, ancestors):
        with self._cache_lock:
            self._ancestry.pop(sid, None)
            while len(self._ancestry) >= 4096:
                self._ancestry.pop(next(iter(self._ancestry)))
            self._ancestry[sid] = tuple(ancestors)

    def scope_current(self, observed):
        return _current_scope(observed)

    def scope_for(self, account_id, directory, session_id):
        # Local owner semantics remain the original host filesystem resolver.
        from ..scope import resolve
        return resolve(account_id, directory)

    def recover_full_output(self, metadata):
        if self.output_root is None:raise OwnerExportError('full_output_root_unbound')
        return full_output(metadata,output_root=self.output_root,maximum=min(MAX_BODY,self.max_bytes))

    def legacy_origin(self, sid):
        """Cheap deny-only classification for capture scheduling.

        True when this epoch's owner journal never started for the session or
        its head records a non-trusted origin. The full snapshot reaches the
        same QUARANTINED decision; this only avoids replaying the history of
        sessions that can never be admitted in this epoch. Never admits.
        """
        if not self.epoch:
            return False
        if not re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid):
            raise OwnerExportError('session_id_invalid')
        # Only the head is read: a paging transport need not resend the verified prefix.
        cached = self._cached_fold(sid)
        db = (self._open([sid], cursors={sid: (cached.revision, cached.previous) if cached else (0, None)})
              if getattr(self, 'remote', False) else self._open([sid]))
        try:
            db.execute('PRAGMA query_only=1')
            row = db.execute('SELECT value FROM kv WHERE key=?',
                             (f"owner-evidence/v2/{self.epoch['epoch_id']}/{sid}/head",)).fetchone()
        finally:
            db.close()
        if row is None:
            return True
        head = json.loads(row[0])
        # An inconsistent head is left to the full snapshot to diagnose.
        return head.get('epoch') == self.epoch and head.get('trust_state') != 'TRUSTED_POST_T0'

    def probe(self, session_ids):
        """Cheap change detector for capture scheduling only, never admission.

        A few point reads per session in one query-only transaction. Equality
        lets capture skip a replay; Bridge still fences every recall with a full
        snapshot, so a missed change can only delay capture, never admit data.
        """
        if not self.epoch:
            return None
        if not all(re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid) for sid in session_ids):
            raise OwnerExportError('session_id_invalid')
        cursor = lambda sid: (lambda cached: (cached.revision, cached.previous) if cached else (0, None))(self._cached_fold(sid))
        db = (self._open(session_ids, cursors={sid: cursor(sid) for sid in session_ids})
              if getattr(self, 'remote', False) else self._open(session_ids))
        try:
            db.execute('PRAGMA query_only=1')
            db.execute('BEGIN')
            one = lambda sql, args: db.execute(sql, args).fetchone()
            rows = [[sid,
                     one('SELECT value FROM kv WHERE key=?', (f"owner-evidence/v2/{self.epoch['epoch_id']}/{sid}/head",)),
                     one('SELECT seq FROM event_sequence WHERE aggregate_id=?', (sid,)),
                     one('SELECT value FROM kv WHERE key=?', ('session-frames/' + sid,)),
                     one('SELECT * FROM session_v2 WHERE id=?', (sid,)),
                     one(f'SELECT count(*),max(seq),max(time_updated),coalesce(sum({OCTETS}),0) FROM session_message WHERE session_id=?', (sid,))]
                    for sid in session_ids]
        finally:
            db.close()
        return digest_bytes(json.dumps(rows, default=lambda v: v.hex() if isinstance(v, bytes) else str(v)).encode())

    def snapshot(self, session_id, consumer=None):
        if self.epoch:
            value=_snapshot_epoch(self, session_id, consumer)
            if self.runtime_guard:self.runtime_guard.check([session_id])
            return value
        if not re.fullmatch(r"ses_[A-Za-z0-9_-]+", session_id):
            raise OwnerExportError("session_id_invalid")
        db = self._open([session_id])
        db.row_factory = sqlite3.Row
        used = 0
        def budget(value):
            nonlocal used
            used += len(json.dumps(value, ensure_ascii=False).encode())
            if used > self.max_bytes:
                raise OwnerExportError("snapshot_byte_budget")
            return value
        def parsed(value):
            if value is None:
                return None
            return json.loads(value)
        def kv(key):
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return budget(row["value"]) if row else None
        def read(sid, *, journal):
            native = db.execute("SELECT * FROM session_v2 WHERE id=?", (sid,)).fetchone()
            session = budget(dict(native)) if native else None
            if session:
                for key in ("metadata", "fork_boundary", "model", "permission", "revert"):
                    if session.get(key) is not None:
                        session[key] = parsed(session[key])
            sequence = db.execute("SELECT seq FROM event_sequence WHERE aggregate_id=?", (sid,)).fetchone()
            # Refuse under the existing budget while consuming rows, before a
            # large session is materialized in Python (capture-stream hotfix).
            raw_rows = []
            for row in db.execute("SELECT id,session_id,type,seq,time_created,time_updated,data FROM session_message WHERE session_id=? ORDER BY seq LIMIT ?",
                                  (sid, self.max_rows + 1)):
                if len(raw_rows) >= self.max_rows:
                    raise OwnerExportError("snapshot_row_budget")
                raw_rows.append(budget(dict(row)))
            frames_raw = kv("session-frames/" + sid)
            frames = parsed(frames_raw)
            prefix = "owner-evidence/v1/" + sid + "/"
            head_raw = kv(prefix + "head")
            head = parsed(head_raw) or {}
            scope = head.get("scope_observation") or {"status": "UNATTESTED", "scope": None,
                                                      "directory": session.get("directory") if session else None,
                                                      "reason": "owner_journal_not_started"}
            gaps, entries = [], []
            if not head:
                gaps.append({"code": "owner_journal_not_started"})
            if scope.get("status") != "ATTESTED":
                gaps.append({"code": "historical_scope_unattested"})
            if not session:
                gaps.append({"code": "owner_session_deleted_or_missing"})
            if journal and head:
                rows = db.execute("SELECT key,value FROM kv WHERE key>=? AND key<? ORDER BY key LIMIT ?",
                                  (prefix + "entry/", prefix + "entry0", self.max_journal + 1))
                previous, revision, last_event_seq = None, 0, None
                for count, row in enumerate(rows):
                    if count >= self.max_journal:
                        raise OwnerExportError("snapshot_journal_budget")
                    raw = budget(row["value"])
                    entry, fields = object_fields(raw)
                    body = "{" + ",".join(k + ":" + v for key, k, v in fields if key != "sha256") + "}"
                    if (digest_bytes(body.encode()) != entry.get("sha256") or entry.get("session_id") != sid
                            or entry.get("revision") != revision + 1 or entry.get("previous_sha256") != previous):
                        raise OwnerExportError("owner_journal_integrity")
                    if revision == 0 and not (entry.get("coverage_start") or {}).get("prior_history_available"):
                        gaps.append({"code": "owner_history_before_journal_unavailable", "first_event_seq": entry.get("event_seq")})
                    if entry.get("event_type") != "owner.runtime_frames":
                        if last_event_seq is not None and entry.get("event_seq") != last_event_seq + 1:
                            gaps.append({"code": "owner_event_sequence_gap", "after": last_event_seq, "before": entry.get("event_seq")})
                        last_event_seq = entry.get("event_seq")
                    if (entry.get("scope_observation") or {}).get("status") != "ATTESTED":
                        gaps.append({"code": "owner_journal_scope_unattested", "revision": entry["revision"]})
                    previous, revision = entry["sha256"], entry["revision"]
                    entries.append(entry)
                if previous != head.get("sha256") or revision != head.get("revision"):
                    raise OwnerExportError("owner_journal_head_integrity")
                if sequence and head.get("event_seq") != sequence["seq"]:
                    gaps.append({"code": "owner_journal_behind_projection", "event_seq": sequence["seq"], "journal_event_seq": head.get("event_seq")})
            watermark = {"event_seq": sequence["seq"] if sequence else None,
                         "journal_revision": head.get("revision"), "journal_head_sha256": head.get("sha256"),
                         "projection_sha256": _json_digest({"session": dict(native) if native else None, "messages": raw_rows}),
                         "frames_sha256": digest_bytes((frames_raw or "null").encode())}
            return {"session_id": sid, "session": session,
                    "message_rows": [{**row, "data": parsed(row["data"])} for row in raw_rows],
                    "watermark": watermark, "journal": entries, "scope_observation": scope, "frames": frames, "gaps": gaps}
        try:
            db.execute("PRAGMA query_only=1")
            db.execute("BEGIN")
            result = read(session_id, journal=True)
            seen, pending, ancestors = {session_id}, [], []
            def parents(snapshot):
                session = snapshot["session"] or {}
                return [x for x in (session.get("parent_id"), session.get("fork_session_id")) if x]
            pending.extend((sid, (session_id,)) for sid in parents(result))
            while pending:
                sid, lineage_path = pending.pop()
                if sid in lineage_path:
                    result["gaps"].append({"code": "owner_ancestor_cycle", "session_id": sid})
                    continue
                if sid in seen:
                    continue
                if len(seen) >= self.max_ancestors:
                    raise OwnerExportError("ancestor_depth_budget")
                seen.add(sid)
                # Ancestor history needs the same integrity/start/gap checks as
                # the requested child. A current head cannot erase old gaps.
                value = read(sid, journal=True)
                ancestors.append({k: value[k] for k in ("session_id", "watermark", "scope_observation", "gaps")})
                pending.extend((parent, (*lineage_path, sid)) for parent in parents(value))
            result.update({"schema": 1, "consistent": True, "ancestors": ancestors,
                           "observed_at": time.time(), "privacy_admission_required": True})
            db.rollback()
            return result
        finally:
            db.close()


def _current_scope(observed):
    """Verify today's location against the original owner observation, not vice versa."""
    if observed.get('status') != 'ATTESTED':
        return False
    proof = observed.get('proof') or {}
    directory = Path(observed.get('directory') or '')
    try:
        if str(directory.resolve(strict=True)) != str(directory):
            return False
        if proof.get('kind') == 'owner_non_git_observation':
            return not any((p / '.git').exists() for p in (directory, *directory.parents))
        if proof.get('kind') == 'owner_git_head_observation':
            gitdir = Path(proof['gitdir'])
            if str(gitdir.resolve(strict=True)) != str(gitdir):
                return False
            # A new nested worktree must not inherit the old directory binding.
            marker = next((p / '.git' for p in (directory, *directory.parents) if (p / '.git').exists()), None)
            if marker is None:
                return False
            actual = marker.resolve() if marker.is_dir() else (marker.parent / marker.read_text().strip().removeprefix('gitdir: ')).resolve()
            return actual == gitdir and (gitdir / 'HEAD').read_text().strip() == proof['head']
    except (OSError, ValueError, KeyError):
        pass
    return False


def _file_part(part, maximum):
    """Inspect self-contained native file bytes; never open/fetch a URI."""
    uri, mime = part.get('uri'), part.get('mime')
    if not isinstance(uri, str) or not isinstance(mime, str):
        raise OwnerExportError('file_part_privacy_shape')
    mime_fields = mime.lower().split(';')
    declared = mime_fields[0]
    if mime_fields[1:] not in ([], ['charset=utf-8'], ['charset=us-ascii']):
        raise OwnerExportError('file_part_privacy_charset_unqualified')
    if not (declared.startswith('text/') or declared in
            ('application/json', 'application/xml', 'application/javascript')):
        raise OwnerExportError('file_part_privacy_encoding_unqualified')
    # Only the owner's admitted representation is available. Local paths and
    # network URLs cannot establish historical bytes or privacy permission.
    if not uri.startswith('data:') or ',' not in uri:
        raise OwnerExportError('file_part_privacy_uri_unqualified')
    header, encoded = uri[5:].split(',', 1)
    fields = header.lower().split(';')
    if (fields[0] != declared or fields[-1] != 'base64'
            or fields[1:-1] not in ([], ['charset=utf-8'], ['charset=us-ascii'])):
        raise OwnerExportError('file_part_privacy_mime_or_encoding')
    if mime_fields[1:] and mime_fields[1:] != (fields[1:-1] or ['charset=utf-8']):
        raise OwnerExportError('file_part_privacy_charset_mismatch')
    if len(encoded) > ((maximum + 2) // 3) * 4:
        raise OwnerExportError('file_part_privacy_budget')
    try:
        raw = base64.b64decode(encoded, validate=True)
        text = raw.decode('ascii' if fields[1:-1] == ['charset=us-ascii'] else 'utf8')
    except (ValueError, UnicodeError):
        raise OwnerExportError('file_part_privacy_bytes_invalid') from None
    if len(raw) > maximum:
        raise OwnerExportError('file_part_privacy_budget')
    return {'kind':'native_admitted_file_part', 'sha256':digest_bytes(raw),
            'bytes':len(raw), 'mime':declared, 'text':text, 'name':part.get('name'),
            'independent_evidence':False, 'privacy_admission_required':True}


VERIFIED_OUTPUT_CACHE_BYTES = 16 * 1024 * 1024


def _verified_output(reader, metadata):
    """A full output once recovered under its receipt, keyed by that receipt's sha256.

    The verdict is a pure function of the attested bytes, so it stays valid after
    the native runtime evicts the file (it keeps only its last exited shells).
    """
    receipt = metadata.get('outputReceipt') or {}
    cache = getattr(reader, '_verified_outputs', None)
    if not isinstance(receipt, dict) or cache is None:
        return None
    return cache.get((receipt.get('sha256'), receipt.get('bytes')))


def _remember_output(reader, found, text):
    cache = getattr(reader, '_verified_outputs', None)
    if cache is None or len(text) > VERIFIED_OUTPUT_CACHE_BYTES:
        return
    key = (found['sha256'], found['bytes'])
    cache.pop(key, None)
    while cache and sum(len(item['text']) for item in cache.values()) + len(text) > VERIFIED_OUTPUT_CACHE_BYTES:
        cache.pop(next(iter(cache)))
    cache[key] = {**found, 'content_bytes': None, 'text': text}


def _output_available(reader, value):
    """Whether the walk below would recover this value's full output right now, without decoding it."""
    receipt = value.get('outputReceipt') or {}
    metadata = value
    try:
        if isinstance(receipt, dict) and 'shell_id' in receipt and 'outputPath' not in value:
            if value.get('id') != receipt.get('shell_id') or value.get('status') == 'running':
                raise OwnerExportError('native_shell_output_not_terminal')
            metadata = {**value, 'outputPath': value.get('file')}
        reader.recover_full_output(metadata)
        return True
    except (OwnerExportError, OSError, UnicodeError, TypeError):
        return _verified_output(reader, metadata) is not None


def _privacy_material(value, reader, gaps, recovered, *, content_part=False, excluded=None, stateful=None):
    """Recover owner-held opaque encodings before policy classification.

    Never reread original user paths. A part whose bytes cannot be inspected
    (binary attachments and images, outputs whose full body is gone or was never
    sealed) is excluded from memory, never the whole session: records carry only
    a message's text parts and a tool's displayed text, which are themselves
    privacy inputs here. Exclusions are reported in ``excluded``.

    ``stateful`` (a list) receives a mark whenever a decision consulted reader state (recovered full outputs) rather
    than the value's own bytes; a walk that left it empty is a pure function of the value (see _privacy_material_rows).
    """
    exclude = (lambda code: excluded.append({'code': code})) if excluded is not None else (lambda code: None)
    if isinstance(value, list):
        for item in value:
            _privacy_material(item, reader, gaps, recovered, content_part=content_part, excluded=excluded, stateful=stateful)
    elif isinstance(value, dict):
        supervisor=value.get('supervisor') if isinstance(value.get('supervisor'),dict) else {}
        # A generic ToolOutput receipt seals only its displayed wrapper. It
        # cannot clear a producer's explicit missing-original boundary.
        if value.get('outputSealGap') or supervisor.get('outputSealGap'):
            exclude('native_shell_output_unsealed')
        if value.get('type') == 'file' and (content_part or 'uri' in value or 'mime' in value):
            try:
                recovered.append(_file_part(value, min(MAX_BODY, reader.max_bytes)))
            except OwnerExportError:
                exclude('file_part_privacy_bytes_unresolved')
        files = value.get('files')
        if isinstance(files, list):
            for index, item in enumerate(files):
                # Native attachments are objects; a list of path strings (an assistant step's
                # snapshot.files) is ordinary inline text, already part of the scanned row.
                if not isinstance(item, dict):
                    continue
                try:
                    found = attachment({**value, 'id':value.get('id', 'owner_event')}, index,
                                       maximum=min(MAX_BODY, reader.max_bytes))
                    mime = (found.get('mime') or '').split(';')[0]
                    if not (mime.startswith('text/') or mime in ('application/json', 'application/xml', 'application/javascript')):
                        raise OwnerExportError('attachment_privacy_encoding_unqualified')
                    text = found.pop('content_bytes').decode('utf8')
                    recovered.append({**found, 'text':text, 'name':item.get('name')})
                except (OwnerExportError, UnicodeError, KeyError, TypeError):
                    exclude('attachment_privacy_bytes_unresolved')
        # Native ToolOutput marks a byte-bounded model result with outputPath and
        # outputReceipt. A bare `truncated` is a producer page/match limit (read
        # offset/limit, grep, list): the recorded content is complete.
        receipt=value.get('outputReceipt') or {}
        sealed_shell=isinstance(receipt,dict) and 'shell_id' in receipt
        if sealed_shell or (value.get('truncated') is True and ('outputPath' in value or 'outputReceipt' in value)):
            if stateful is not None:
                # The verdict depends on which full outputs the reader holds; what it needs to ask again is kept.
                stateful.append({'value': {k: value[k] for k in ('id', 'status', 'file', 'outputPath', 'outputReceipt') if k in value},
                                 'available': _output_available(reader, value)})
            try:
                metadata=value
                if sealed_shell and 'outputPath' not in value:
                    if value.get('id')!=receipt.get('shell_id') or value.get('status')=='running':
                        raise OwnerExportError('native_shell_output_not_terminal')
                    metadata={**value,'outputPath':value.get('file')}
                found = reader.recover_full_output(metadata)
                text = found['content_bytes'].decode('utf8')
                _remember_output(reader, found, text)
                recovered.append({**found, 'content_bytes':None, 'text':text})
            except (OwnerExportError, OSError, UnicodeError, TypeError):
                cached = _verified_output(reader, metadata)
                if cached is not None:
                    recovered.append(dict(cached))
                else:
                    exclude('truncated_output_privacy_unresolved')
        else:
            shell_output=value.get('output') if isinstance(value.get('output'),dict) else {}
            view=supervisor.get('output') if isinstance(supervisor.get('output'),dict) else {}
            unsealed=((value.get('type')=='shell' and shell_output.get('truncated') is True)
                or (type(view.get('skipped')) is int and view['skipped']>0) or supervisor.get('outputSealGap'))
            if unsealed:
                # Historical producer previews had no original-body seal. Their
                # missing bytes cannot be inferred from a present-day capture file.
                exclude('native_shell_output_unsealed')
        state=value.get('state') if isinstance(value.get('state'),dict) else {}
        metadata=state.get('metadata') if isinstance(state.get('metadata'),dict) else {}
        shell_receipt=metadata.get('outputReceipt') if isinstance(metadata.get('outputReceipt'),dict) else {}
        # Native shell clips before ToolOutput, so a seal for its clipped wrapper
        # cannot stand in for the producer's original stream. Other tools' page
        # limits (read/grep/list) remain complete journal records.
        if (value.get('type')=='tool' and value.get('name')=='shell'
                and metadata.get('truncated') is True and 'shell_id' not in shell_receipt):
            exclude('native_shell_output_unsealed')
        for key, item in value.items():
            if key in ('row_json', 'prior_row_json') and isinstance(item, str):
                _privacy_material(json.loads(item), reader, gaps, recovered, excluded=excluded, stateful=stateful)
            elif key != 'files':
                _privacy_material(item, reader, gaps, recovered, content_part=(key == 'content'), excluded=excluded, stateful=stateful)


def _privacy_material_rows(rows, reader, gaps, recovered, excluded):
    """``_privacy_material(rows, ...)`` for a session's message rows, remembering each row's result on the reader.

    A warm read walked every row of the session again (34 ms for 556 rows, linear in session size) although the rows
    the owner reported unchanged kept the same parsed object (remote_owner.cached_row). A row whose walk was a pure
    function of its bytes (``stateful`` untouched, no privacy gap) replays the exact recovered items and exclusions it
    produced, in the same order; a row whose decision consulted the reader's full outputs is walked again every time.
    """
    known = getattr(reader, 'row_privacy', None)
    if known is None:
        _privacy_material(rows, reader, gaps, recovered, excluded=excluded)
        return
    for row in rows:
        remembered = known(row)
        if remembered is not None:
            recovered.extend(remembered[0])
            excluded.extend(remembered[1])
            continue
        seen_recovered, seen_excluded, seen_gaps, stateful = len(recovered), len(excluded), len(gaps), []
        _privacy_material(row, reader, gaps, recovered, excluded=excluded, stateful=stateful)
        if not stateful and len(gaps) == seen_gaps:
            reader.remember_row_privacy(row, recovered[seen_recovered:], excluded[seen_excluded:])


class PrivacyRef:
    """A verified privacy input carried by reference: one ACP capture's originals, their exact journal strings.

    A long ACP session's history is tens of thousands of originals (2026-10-21: 32 131 in a 6.9 MB session, 173 MB of
    journal) that every snapshot parsed and every consumer serialized and hashed again to look up a privacy verdict it
    already held: about a second per recall before any retrieval. The originals are immutable journal content and the
    capture's entry sha256 (verified in the hash chain when it was folded) is a digest of all of them, so it is the
    memo key; the originals are parsed only when a consumer has no verdict for that key yet. ``values()`` returns the
    originals exactly as they were appended before: each one stands where this element stands (same depth).
    """
    __slots__ = ('_raws', '_packed', '_count', 'digest', '_materials', '_references', '_identity')

    def __init__(self, raws, digest, *, packed=None, count=None):
        if not isinstance(digest, str) or not HEX.fullmatch(digest):
            raise OwnerExportError('privacy_ref_digest_invalid')
        self._raws, self.digest = (None, digest) if packed is not None else (tuple(raws), digest)
        self._packed, self._count = packed, (count if packed is not None else len(self._raws))
        self._materials, self._references, self._identity = None, None, None

    @classmethod
    def from_packed(cls, packed, count, digest):
        """Originals kept compressed by the fold (``pack_originals``)."""
        return cls((), digest, packed=packed, count=count)

    @classmethod
    def from_material(cls, identity, references, materials, digest):
        value = cls((), digest)
        value._identity, value._references, value._materials = identity, references, materials
        value._count = len(references)
        return value

    def raws(self):
        if self._references is not None:
            return tuple(unpack(self._identity, ref, self._materials) for ref in self._references)
        return self._raws if self._packed is None else tuple(zlib.decompress(self._packed).decode('utf8').split('\0'))

    def values(self):
        return [json.loads(raw) for raw in self.raws()]

    def __len__(self):
        return self._count

    def __eq__(self, other):
        return isinstance(other, PrivacyRef) and other.digest == self.digest

    def __hash__(self):
        return hash(self.digest)

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __repr__(self):
        return f'PrivacyRef({self.digest[:12]}, {self._count} originals)'


def pack_originals(raws):
    """An ACP capture's original strings, compressed, joined by NUL (a JSON text never contains a literal NUL)."""
    return zlib.compress('\0'.join(raws).encode('utf8'), 1)


def privacy_items(element, depth):
    """The (element, depth) pairs a privacy input stands for: a PrivacyRef's originals at the depth they had when
    they were appended one by one."""
    if isinstance(element, PrivacyRef):
        for value in element.values():
            yield value, depth
    else:
        yield element, depth


class SnapshotConsumer:
    """Receives a snapshot's journal material as it is verified, after per-session revisions.

    ``since`` maps a session id to the journal revision already consumed (absent: 0).
    A consumer that is behind a session's cached replay gets that session replayed
    from its first entry; only revisions after ``since`` are delivered.
    """
    def __init__(self, since=None):
        self.since = dict(since or {})

    def after(self, sid):
        return self.since.get(sid, 0)

    def entry(self, sid, entry):
        """A verified journal entry: privacy input."""

    def mutation(self, sid, mutation):
        """A verified message mutation with its owner proof."""

    def recovered(self, sid, item):
        """Owner-held material recovered for a journal entry: privacy input."""


class _Summary(SnapshotConsumer):
    def after(self, sid):
        return float('inf')


# Verification only: admission, scope and watermarks without the journal's history.
SUMMARY = _Summary()


class _Collect(SnapshotConsumer):
    """The original contract: every entry, mutation and recovered item, in journal order."""
    def __init__(self):
        super().__init__()
        self.entries, self.mutations, self.recovered_items = {}, {}, {}

    def entry(self, sid, entry):
        self.entries.setdefault(sid, []).append(entry)

    def mutation(self, sid, mutation):
        self.mutations.setdefault(sid, []).append(mutation)

    def recovered(self, sid, item):
        self.recovered_items.setdefault(sid, []).append(item)


class _Fold:
    """Verified replay of one session's journal prefix: what later entries and the final checks need.

    The journal is append-only and hash-chained. The first fold verifies every entry
    from T0; a later fold continues from ``previous`` and each new entry must link to it.
    """
    def __init__(self, trust_state, last_session, keep_rows=True):
        self.trust_state, self.last_session = trust_state, last_session
        # What ``replay`` holds per row: the parsed row, or only a digest of it (a reader consuming new entries needs no more).
        # The parsed rows of one long session were hundreds of megabytes in RAM and in its checkpoint (2026-11-05).
        self.keep_rows = keep_rows
        self.gaps, self.shas = [], []
        self.provenance, self.replay, self.row_bytes = {}, {}, {}
        self.acp_pending, self.acp_history, self.acp_keys = {}, [], []
        # What the ACP originals' privacy recovery found, decided when each capture was folded (see _fold_entry).
        self.acp_recovered = []
        # A remote reader keeps each capture's originals compressed here, index-aligned with acp_history, and the
        # retained coverage without them (2026-10-21: 658 MB of ACP originals across the cached folds of 166
        # sessions, uncounted by the fold budget, were most of capture's 2.74 GB first-cycle peak). None: the capture
        # keeps its raw strings (a local reader's helper reads them).
        self.acp_packed = []
        self.acp_materials = {}
        # A lean fold judges a capture's originals when it folds them and keeps the verdict instead: by capture sha256, the
        # (learned secrets, private) of its originals and what they recovered (a judge-less reader keeps nothing).
        self.acp_verdicts = {}
        self.reconciled_coverage_gaps = []
        self.previous, self.revision, self.prior_seq, self.prior_frames = None, 0, None, None
        self.observations = {}
        self.compressed = False
        self.terminal = {}
        self.parent_refs, self.unresolved = set(), 0
        self.privacy_gaps, self.excluded = [], []
        # Incremental projection (.21): pages of the open checkpoint generation, the last
        # VERIFIED final generation {generation, reset_generation, revision, digest}, and
        # placeholder hashes for rows only pages attest (content resolves from the table).
        self.projection_pages, self.projection_final, self.placeholders = {}, None, {}
        # The last entries' delivered material, for a consumer slightly behind this fold:
        # (revision, raw bytes, entry, mutations, recovered), at most RECENT_FOLD_BYTES raw.
        self.recent, self.recent_bytes = [], 0

    @classmethod
    def restore(cls, fields):
        """A fold from its saved fields (fold_checkpoint), with every field a fold of this code has."""
        other = cls('LEGACY_QUARANTINED', None)
        missing = set(other.__dict__) - set(fields)
        if missing or set(fields) - set(other.__dict__) - {'restored'}:
            raise ValueError('fold_fields_changed')
        other.__dict__.update(fields)
        other.restored = False
        return other

    def copy(self):
        other = _Fold.__new__(_Fold)
        for key, value in self.__dict__.items():
            setattr(other, key, value.copy() if isinstance(value, (dict, list, set)) else value)
        return other

    def size(self):
        return ((sum(self.row_bytes.values()) if self.keep_rows else 96 * len(self.row_bytes)) + 64 * len(self.shas) + self.recent_bytes +
                sum(len(page['packed_data']) + 512 for page in self.acp_materials.values()) +
                sum(len(item[0]) for item in self.acp_packed if isinstance(item, tuple)))

    def window(self, after):
        """The recent records after ``after`` when they reach back to it, else None."""
        if after >= self.revision:
            return []
        records = [record for record in self.recent if record[0] > after]
        return records if records and records[0][0] == after + 1 else None


def _canonical_digest(row):
    """The journal's source_hash of a row, from the row: the recorder's serialization (_canonical_row), as a placeholder is checked."""
    return digest_bytes(json.dumps(row, separators=(',', ':'), ensure_ascii=False).encode('utf8', 'surrogatepass'))


def _row_digest(row):
    return _canonical_digest(row)


def _held(state, row, source_hash=None):
    return row if state.keep_rows else (source_hash or _canonical_digest(row))


def _forget_fold(reader, sid):
    with reader._cache_lock:
        reader._journal_cache.pop(sid, None)
        reader.__dict__.get('_uncached_restored', set()).discard(sid)
    if getattr(reader, 'checkpoints', None) is not None:
        reader.checkpoints.discard(sid)
    reader.transport_stats = getattr(reader, 'transport_stats', {})
    reader.transport_stats['fold_forgotten'] = reader.transport_stats.get('fold_forgotten', 0) + 1


class _KeepRows(Exception):
    """A digest disagreed where the rows may still be equal by value: read this session again holding parsed rows."""


class _RowsNeeded(Exception):
    """A lean read met a row it holds only by identity and now needs the bytes of: read the rows themselves."""


# Raw journal bytes of recently folded entries kept per cached fold (see _Fold.window):
# a capture sync's own scope and freshness checks fold a few entries ahead of it.
RECENT_FOLD_BYTES = 2 * 1024 * 1024


# Pages a long journal may take in one snapshot (each at most the reader's byte budget).
MAX_JOURNAL_PAGES = 4096


class _WholeJournal(Exception):
    """A paged owner whose ACP check covers only its page: re-read ACP sessions from their first entry."""
# Local journal entries read per query while folding.
LOCAL_JOURNAL_BATCH = 256


def _fold_entry(reader, sid, state, raw_value, observation, consumer):
    entry, body_sha = verified_object(raw_value)
    if (entry.get('schema') != 2 or entry.get('session_id') != sid or entry.get('epoch') != reader.epoch
            or body_sha != entry.get('sha256') or entry.get('previous_sha256') != state.previous
            or type(entry.get('revision')) is not int or entry['revision'] != state.revision+1):
        raise OwnerExportError('owner_journal_integrity')
    if type(entry.get('observed_at_ms')) is not int or entry['observed_at_ms'] < reader.epoch['t0_unix_ms']:
        raise OwnerExportError('owner_event_before_epoch')
    before_seq, after_seq = entry.get('event_seq_before'), entry.get('event_seq_after')
    if type(before_seq) is not int or type(after_seq) is not int or after_seq < before_seq:
        raise OwnerExportError('owner_sequence_shape')
    gaps = state.gaps
    if state.prior_seq is not None and before_seq != state.prior_seq:
        gaps.append({'code':'owner_event_sequence_gap','revision':entry['revision']})
    baseline = entry.get('baseline') or {}
    if not state.revision and (baseline.get('trust_status') != 'TRUSTED_POST_T0' or baseline.get('message_ids')):
        state.trust_state = 'LEGACY_QUARANTINED'
    frame = entry.get('frame_revision') or {}
    if state.prior_frames is not None and frame.get('before_sha256') != state.prior_frames:
        gaps.append({'code':'owner_frame_revision_gap','revision':entry['revision']})
    state.prior_frames = frame.get('after_sha256')
    for gap in entry.get('source_gaps') or []:
        if gap.get('code') == 'owner_coverage_material_budget' and (entry.get('event') or {}).get('surface') == 'acp':
            gap = {**gap, 'operation_id': entry['event'].get('operation_id')}
        gaps.append(gap)
    entry_observation = entry.get('scope_observation') or {}
    entry_scope = entry_observation.get('scope')
    if entry_observation.get('status') != 'ATTESTED':
        gaps.append({'code':'owner_scope_unattested','revision':entry['revision']})
    if entry_scope != observation.get('scope'):
        gaps.append({'code':'owner_historical_scope_mixed','revision':entry['revision']})
    state.observations.setdefault(json.dumps(entry_observation, sort_keys=True), entry_observation)
    if entry.get('event_type') == 'owner.coverage_material':
        material = entry.get('event') or {}
        if material.get('surface') != 'acp_material':
            raise OwnerExportError('owner_acp_material_surface')
        try:
            page = accept_page(material.get('page'))
            previous_page = state.acp_materials.get(page['id'])
            if previous_page is not None and previous_page != page:
                raise ValueError('acp_material_page_conflict')
            state.acp_materials[page['id']] = page
        except (ValueError, TypeError, KeyError) as error:
            raise OwnerExportError(str(error)) from error
    if entry.get('event_type') in ('owner.coverage_intent','owner.coverage_completed'):
        coverage = entry.get('event') or {}
        oid = coverage.get('operation_id')
        if coverage.get('surface') != 'acp' or not isinstance(oid,str):
            gaps.append({'code':'owner_coverage_surface_unresolved'})
        elif entry['event_type'] == 'owner.coverage_intent':
            if oid in state.acp_pending: raise OwnerExportError('owner_coverage_operation_duplicate')
            state.acp_pending[oid] = coverage
        else:
            intent = state.acp_pending.get(oid)
            if (not intent or coverage.get('binding') != intent.get('binding')
                    or coverage.get('operation') != intent.get('operation')
                    or coverage.get('outcome') not in ('completed','failed','reconciled')):
                gaps.append({'code':'owner_coverage_completion_unresolved','operation_id':oid})
            else:
                if coverage.get('outcome') == 'reconciled' and coverage.get('reconciliation') != {
                        'original_outcome':'unknown', 'mutation_replayed':False, 'witness':'current_verified_official_CAS'}:
                    raise OwnerExportError('owner_coverage_reconciliation_invalid')
                if coverage.get('outcome') == 'reconciled':
                    healed = [gap for gap in gaps if gap.get('operation_id') == oid and gap.get('code') in
                              ('owner_coverage_material_budget', 'owner_coverage_completion_unresolved')]
                    state.reconciled_coverage_gaps.extend({**gap, 'resolved_by_revision':entry['revision'],
                        'original_failure_retained':True} for gap in healed)
                    gaps[:] = [gap for gap in gaps if gap not in healed]
                binding=coverage.get('binding') or {}
                if binding.get('hostSessionID')!=sid or binding.get('workspace')!=observation.get('directory'):
                    gaps.append({'code':'acp_owner_binding_mismatch'})
                paged = coverage.get('originals_format') == MATERIAL_FORMAT
                references = coverage.get('originals') or []
                try:
                    coverage = resolve_capture(coverage, state.acp_materials)
                except (ValueError, TypeError, KeyError) as error:
                    raise OwnerExportError(str(error)) from error
                whole = all(isinstance(o, dict) and isinstance(o.get('raw_json'), str) and '\0' not in o['raw_json']
                            for o in coverage.get('originals') or [])
                lean_fold = getattr(reader, 'lean_rows', False) and not state.keep_rows and whole
                if lean_fold:
                    # Only their sources are asked of them again (see finish()); the owner's verdict is by count and fingerprint.
                    sources = references if paged else coverage.get('originals') or []
                    judge = getattr(reader, 'row_judge', None)
                    if judge is not None:
                        ref = PrivacyRef([o['raw_json'] for o in coverage.get('originals') or []], entry['sha256'])
                        state.acp_verdicts[entry['sha256']] = judge(ref, 1)
                    state.acp_packed.append('judged')
                    state.acp_history.append({'originals': [{'source': {'messageID': (o.get('source') or {}).get('messageID')}} if isinstance(o, dict) else {}
                                                            for o in sources]})
                elif getattr(reader, 'remote', False) and paged:
                    state.acp_packed.append({'identity': coverage['identity'], 'material_refs': references})
                    state.acp_history.append({**coverage, 'originals': references})
                elif getattr(reader, 'remote', False):
                    sources = coverage.get('originals') or []
                    raws = [o.get('raw_json') if isinstance(o, dict) else None for o in sources]
                    whole = all(isinstance(raw, str) and '\0' not in raw for raw in raws)
                    state.acp_packed.append((pack_originals(raws), len(raws)) if whole else None)
                    state.acp_history.append({**coverage, 'originals': [
                        {k: v for k, v in o.items() if k != 'raw_json'} if isinstance(o, dict) else o for o in sources]}
                        if whole else coverage)
                else:
                    state.acp_packed.append(None)
                    state.acp_history.append(coverage)
                state.acp_keys.append(entry['sha256'])
                del state.acp_pending[oid]
                # The originals' recoverable parts (files, sealed outputs) are decided once, when the capture is
                # folded, as every journal entry's are below; finish() hands consumers the originals by reference.
                originals = []
                for original in coverage.get('originals') or []:
                    try:
                        originals.append(json.loads(original['raw_json']))
                    except (KeyError, TypeError, ValueError):
                        state.privacy_gaps.append({'code': 'acp_original_unparsable'})
                recovered_here = [] if lean_fold else state.acp_recovered
                _privacy_material(originals, reader, state.privacy_gaps, recovered_here, excluded=state.excluded)
                if lean_fold and getattr(reader, 'row_judge', None) is not None:
                    for item in recovered_here:
                        secrets, flag = reader.row_judge(item, 1)
                        held = state.acp_verdicts[entry['sha256']]
                        state.acp_verdicts[entry['sha256']] = (frozenset(held[0]) | frozenset(secrets), held[1] or flag)
    if entry.get('event_type') in ('owner.projection_checkpoint', 'owner.projection_reset'):
        _fold_projection(entry, state, gaps)
    state.compressed = state.compressed or entry.get('event_type') == 'session.context.compressed'
    state.last_session = entry.get('after_session') or entry.get('before_session') or state.last_session
    emit = entry['revision'] > consumer.after(sid)
    mutations = []
    for item in entry.get('message_mutations') or []:
        raw = item.get('row_json')
        if raw is None and item.get('op') == 'delete':
            # .21 hash-linked tombstone: the before-image's bytes live in the entry that
            # journaled that revision (or a checkpoint page); the hash must match what
            # this fold knows for the row, or the tombstone is unresolved.
            mid = item.get('message_id')
            known = (state.provenance.get(mid) or {}).get('source_hash') or state.placeholders.get(mid)
            if (not isinstance(mid, str) or item.get('source_hash') != known or item.get('scope') != entry_scope):
                if state.trust_state == 'TRUSTED_POST_T0':
                    raise OwnerExportError('owner_tombstone_unresolved')
            row = state.replay.get(mid) if state.keep_rows else None
            row = row or {'id': mid, 'session_id': sid, 'seq': item.get('source_sequence')}
            state.replay.pop(mid, None)
            state.row_bytes.pop(mid, None)
            state.placeholders.pop(mid, None)
            proof = {'epoch_id':reader.epoch['epoch_id'],'journal_revision':entry['revision'],
                     'journal_head_sha256':entry['sha256'],'entry_sha256':entry['sha256'],
                     'event_id':entry.get('event_id'),'owner_event_seq':entry.get('event_seq'),'owner_event_type':entry.get('event_type'),
                     'observed_at_ms':entry['observed_at_ms'],'scope':item.get('scope'),
                     'source_hash':item['source_hash'],'origin_status':item.get('trust_status')}
            mutation = {**item,'row':row,'owner_proof':proof}
            state.provenance[mid] = {k:mutation[k] for k in ('source_hash','source_revision','origin','trust_status','owner_proof','op')}
            mutations.append(mutation)
            continue
        if not isinstance(raw,str) or digest_bytes(raw.encode()) != item.get('source_hash'):
            raise OwnerExportError('owner_mutation_hash_mismatch')
        row = json.loads(raw)
        if (row.get('id') != item.get('message_id') or row.get('session_id') != sid
                or row.get('seq') != item.get('source_sequence') or item.get('scope') != entry_scope):
            raise OwnerExportError('owner_mutation_identity_mismatch')
        if item.get('prior_row_json') is not None:
            if digest_bytes(item['prior_row_json'].encode()) != item.get('prior_source_hash'):
                raise OwnerExportError('owner_prior_mutation_hash_mismatch')
            prior_row = json.loads(item['prior_row_json'])
            if prior_row.get('id') != row['id'] or prior_row.get('session_id') != sid:
                raise OwnerExportError('owner_prior_mutation_identity_mismatch')
        if item.get('op') == 'upsert':
            if row['id'] in state.placeholders:
                # the row's prior revision is attested by a checkpoint page only; the hash link is the check
                if item.get('prior_source_hash') not in (None, state.placeholders[row['id']]):
                    raise OwnerExportError('owner_revision_before_image_mismatch')
                state.placeholders.pop(row['id'], None)
            elif row['id'] in state.replay:
                # A before-image is either repeated in full or linked by the hash of the row's
                # last journaled revision; both must be exactly that revision.
                if item.get('prior_row_json') is not None:
                    if state.replay[row['id']] != _held(state, json.loads(item['prior_row_json']) if state.keep_rows else None, item.get('prior_source_hash')):
                        if not state.keep_rows:
                            raise _KeepRows(sid)
                        raise OwnerExportError('owner_revision_before_image_mismatch')
                elif item.get('prior_source_hash') is None:
                    raise OwnerExportError('owner_revision_before_image_missing')
                elif item['prior_source_hash'] != state.provenance[row['id']]['source_hash']:
                    raise OwnerExportError('owner_revision_before_image_mismatch')
            state.replay[row['id']] = _held(state, row, item['source_hash'])
            state.row_bytes[row['id']] = len(raw)
        elif item.get('op') == 'delete':
            if row['id'] not in state.replay or state.replay[row['id']] != _held(state, row, item['source_hash']):
                if not state.keep_rows and row['id'] in state.replay:
                    raise _KeepRows(sid)
                if state.trust_state == 'TRUSTED_POST_T0':
                    raise OwnerExportError('owner_tombstone_unresolved')
            state.replay.pop(row['id'], None)
            state.row_bytes.pop(row['id'], None)
        else:
            raise OwnerExportError('owner_mutation_operation_invalid')
        # Structural origin metadata, never regex citations in assistant prose.
        for edge in origin_edges(row.get('data') or {}):
            origin = edge['value']
            candidates = [origin.get(k) for k in ('sessionID','session_id','sender','sourceSessionID','workerSessionID','logicalSessionID')]
            found = [p for p in candidates if isinstance(p,str) and re.fullmatch(r'ses_[A-Za-z0-9_-]+',p) and p != sid]
            state.parent_refs.update(found)
            if not found:
                state.unresolved += 1
        proof = {'epoch_id':reader.epoch['epoch_id'],'journal_revision':entry['revision'],
                 'journal_head_sha256':entry['sha256'],'entry_sha256':entry['sha256'],
                 'event_id':entry.get('event_id'),'owner_event_seq':entry.get('event_seq'),'owner_event_type':entry.get('event_type'),
                 'observed_at_ms':entry['observed_at_ms'],'scope':entry_scope,
                 'source_hash':item['source_hash'],'origin_status':item.get('trust_status')}
        mutation = {**item,'row':row,'owner_proof':proof}
        state.provenance[row['id']] = {k:mutation[k] for k in ('source_hash','source_revision','origin','trust_status','owner_proof','op')}
        mutations.append(mutation)
    # Privacy recovery of a journal entry depends only on its verified bytes (and
    # outputs keep their verdict by sha256), so it is decided once per entry.
    recovered = []
    _privacy_material([entry], reader, state.privacy_gaps, recovered, excluded=state.excluded)
    if getattr(reader, 'lean_rows', False):
        # A consumer judging this entry would parse row_json again into the row just parsed: one object does for both, and
        # holding a large row twice more is most of what its entry costs.
        for mutation, item in zip(mutations, entry.get('message_mutations') or ()):
            if isinstance(item.get('row_json'), str) and len(item['row_json']) >= LARGE_OBJECT and mutation.get('row') is not None and item.get('op') == 'upsert':
                item['row_json_bytes'] = mutation['row_json_bytes'] = len(item['row_json'])
                item['row_json'] = mutation['row_json'] = mutation['row']
    record = (entry['revision'], len(raw_value), entry, mutations, recovered)
    if emit:
        _deliver(consumer, sid, record)
    state.recent.append(record)
    state.recent_bytes += record[1]
    while state.recent and state.recent_bytes > RECENT_FOLD_BYTES:
        state.recent_bytes -= state.recent.pop(0)[1]
    state.terminal = entry
    state.shas.append(entry['sha256'])
    state.previous, state.revision, state.prior_seq = entry['sha256'], entry['revision'], after_seq


def _canonical_row(row):
    """The recorder's JSON.stringify of a row: compact, key order preserved, raw unicode."""
    return json.dumps(row, separators=(',', ':'), ensure_ascii=False)


def _fold_projection(entry, state, gaps):
    """Fold one owner.projection_checkpoint/reset entry; a verified final generation
    supersedes earlier projection gaps and re-bases the replay on its pages."""
    projection = entry.get('projection') or {}
    generation = projection.get('generation')
    if type(generation) is not int or not isinstance(projection.get('page'), list):
        gaps.append({'code': 'owner_projection_page_invalid', 'revision': entry['revision']})
        return
    pages = state.projection_pages.setdefault(generation, {})
    for row in projection['page']:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not isinstance(row.get('source_hash'), str):
            gaps.append({'code': 'owner_projection_page_invalid', 'revision': entry['revision']})
            return
        pages[row['id']] = (row['source_hash'], row.get('seq'))
    if not projection.get('final'):
        return
    acc = bytearray(32)
    for rid, (source_hash, seq) in pages.items():
        one = bytes.fromhex(digest_bytes(f'{rid}\x00{source_hash}\x00{seq}'.encode()))
        for i in range(32):
            acc[i] ^= one[i]
    if bytes(acc).hex() != projection.get('digest') or projection.get('count') != len(pages):
        gaps.append({'code': 'owner_projection_digest_mismatch', 'revision': entry['revision']})
        return
    # the attestation: earlier budget/unattested/divergence gaps are history it supersedes
    superseded = [gap for gap in gaps if gap.get('code') in
                  ('owner_projection_budget', 'owner_projection_unattested', 'owner_projection_divergence')]
    for gap in superseded:
        gaps.remove(gap)
    state.projection_final = {'generation': generation, 'reset_generation': projection.get('reset_generation'),
                              'revision': entry['revision'], 'digest': projection['digest'],
                              'verdict': projection.get('verdict'), 'superseded_gaps': len(superseded)}
    # re-base: journaled content stays; rows only the pages attest become placeholders
    replay = {}
    placeholders = {}
    for rid, (source_hash, seq) in pages.items():
        known = state.replay.get(rid)
        if known is not None and (state.provenance.get(rid) or {}).get('source_hash') == source_hash:
            replay[rid] = known
        else:
            placeholders[rid] = source_hash
            state.provenance[rid] = {'source_hash': source_hash, 'source_revision': f'projection:{generation}',
                                     'origin': {'kind': 'projection_page'}, 'trust_status': entry.get('trust_state'),
                                     'owner_proof': {'epoch_id': (entry.get('epoch') or {}).get('epoch_id'),
                                                     'journal_revision': entry['revision'], 'entry_sha256': entry['sha256'],
                                                     'owner_event_type': entry.get('event_type')}, 'op': 'page'}
    state.replay = replay
    state.row_bytes = {rid: state.row_bytes.get(rid, 0) for rid in replay}
    state.placeholders = placeholders
    state.projection_pages = {}


def _deliver(consumer, sid, record):
    _, _, entry, mutations, recovered = record
    for mutation in mutations:
        consumer.mutation(sid, mutation)
    consumer.entry(sid, entry)
    for item in recovered:
        consumer.recovered(sid, item)


def _lean_rows(reader, db, sid, state, session, consumer, gaps, excluded):
    """finish() for a reader that holds no rows: ({row id: digest}, projection digest, row count), each row parsed only when
    this reader has not judged these exact bytes, and released before the next. The same checks as the parsed rows get: the
    journal's digest, an attested placeholder's hash, the privacy walk (replayed, as _privacy_material_rows does, only where it
    was a pure function of the bytes), and the judge's verdict handed to the consumer on every read."""
    table, count = {}, 0
    stream = reader.projection_stream(sid)
    deliver = getattr(consumer, 'row_verdict', None)
    for fetched in db.execute('SELECT id,session_id,type,seq,time_created,time_updated,CAST(data AS BLOB) AS data FROM session_message WHERE session_id=? ORDER BY seq LIMIT ?',
                              (sid, reader.max_rows + 1)):
        count += 1
        if count > reader.max_rows:
            raise OwnerExportError('snapshot_row_budget')
        meta = dict(fetched)
        raw = meta.pop('data')
        rid = meta['id']
        known = reader.row_memo(sid, meta)
        # A full output once recovered keeps its verdict: it is a function of the attested bytes, and the runtime keeps only its last
        # shells (_verified_output). One that could not be read is asked for again, and the row walked again when it can be.
        if known is not None and any(not asked['available'] and _output_available(reader, asked['value']) for asked in known[3]):
            reader.transport_stats['row_output_changed'] = reader.transport_stats.get('row_output_changed', 0) + 1
            known = None
        parsed = None
        def row():
            nonlocal parsed
            if parsed is None:
                if raw is None:
                    raise _RowsNeeded(sid)
                parsed = {**meta, 'data': json.loads(raw)}
            return parsed
        expected = state.placeholders.get(rid)
        if expected is not None and digest_bytes(_canonical_row(row()).encode()) == expected:
            state.placeholders.pop(rid)
            state.replay[rid] = expected
        if known is None:
            seen_excluded, seen_gaps, stateful, found = len(excluded), len(gaps), [], []
            _privacy_material(row(), reader, gaps, found, excluded=excluded, stateful=stateful)
            digest = _canonical_digest(row())
            judge = getattr(reader, 'row_judge', None)
            verdict = None
            if judge is not None:
                # What the row's walk recovered is judged here, as a privacy input at its usual depth, and not carried on: a
                # recovered output can be as large as the row.
                verdict = judge(row(), 2)
                for item in found:
                    secrets, flag = judge(item, 1)
                    verdict = (frozenset(verdict[0]) | frozenset(secrets), verdict[1] or flag)
            del found
            reader.remember_row_memo(sid, meta, len(raw), digest, verdict, excluded[seen_excluded:], stateful, len(gaps) == seen_gaps)
        else:
            digest, verdict = known[0], known[1]
            excluded.extend(known[2])
        if deliver is not None and verdict is not None:
            deliver(sid, verdict)
        if state.replay.get(rid) not in (None, digest):
            # The journal's bytes for this row and the table's parse differently from how the recorder wrote them. The fold kept
            # no row to compare by value, so that comparison is made with one that does.
            raise _KeepRows(sid)
        table[rid] = digest
        stream.add(meta, row)
    return table, stream.hexdigest(session), count


def _snapshot_epoch(reader, session_id, consumer=None):
    """Replay a hash-verified v2 owner journal; one query-only transaction per page.

    Without a consumer every session is replayed from T0 and the snapshot carries
    its whole journal (``journal``, ``mutations``, ``privacy_inputs``). With one, a
    session's verified replay is resumed from the reader's cache, new entries are
    delivered to the consumer, and ``privacy_inputs`` holds only the material read
    outside the journal (session, frames, rows, ACP originals) in this snapshot.
    """
    if not re.fullmatch(r'ses_[A-Za-z0-9_-]+', session_id):
        raise OwnerExportError('session_id_invalid')
    collect = consumer is None
    consumer = _Collect() if collect else consumer
    folds = {}
    for _ in range(MAX_JOURNAL_PAGES):
        try:
            result = _snapshot_page(reader, session_id, consumer, folds, collect)
        except _WholeJournal:
            continue
        except _RowsNeeded:
            reader.rows_by_identity = False
            reader.transport_stats['rows_needed'] = reader.transport_stats.get('rows_needed', 0) + 1
            continue
        except _KeepRows:
            reader.lean_off = True
            folds.clear()
            reader.transport_stats['row_digest_fallback'] = reader.transport_stats.get('row_digest_fallback', 0) + 1
            continue
        if result is not None:
            return result
    raise OwnerExportError('owner_journal_page_budget')


def _cache_key(sid, head, epoch):
    observation = head.get('scope_observation') or {}
    # Replay reads only the observed scope and directory; the head's observed_at
    # changes on every append and must not invalidate the verified prefix.
    replay_observation = {'scope': observation.get('scope'), 'directory': observation.get('directory')}
    return (sid, json.dumps(replay_observation, sort_keys=True), head.get('trust_state', 'LEGACY_QUARANTINED'),
            json.dumps(epoch, sort_keys=True))


def _snapshot_page(reader, session_id, consumer, folds, collect):
    """One page of material: fold what it carries; the snapshot when every session is complete."""
    def cursor(sid):
        known = folds.get(sid)
        state = known[1] if known is not None else (None if collect else reader._cached_fold(sid))
        # The same decision as fold(): a cached fold the consumer is behind beyond its recent
        # window is replayed from the first entry, so its export must start there too.
        if known is None and state is not None and state.window(consumer.after(sid)) is None:
            state = None
        if state is None:
            return (0, None)
        # The owner verifies ACP history over the completions it exports; without whole-journal
        # coverage (see _acp_paged) an ACP session is exported from its first entry.
        if state.acp_keys and getattr(reader, '_acp_paged', None) is False:
            return (0, None)
        return (state.revision, state.previous)
    # Sessions this snapshot still needs: those folded or deferred so far, and on a
    # first page the ancestors this session had last time (a paging owner exports
    # only the ancestors it can find in its current page).
    wanted = [session_id, *folds, *([] if folds or collect else reader._ancestry.get(session_id, ()))]
    # A reader whose callers want no parsed rows (capture, delivery): finish() hashes and judges each row, then lets it go.
    lean = not collect and getattr(reader, 'lean_rows', False) and not getattr(reader, 'lean_off', False)
    if getattr(reader, 'remote', False):
        reader.lean_read = lean
    # Only a remote transport pages; a local reader reads every journal in full from its database.
    db = (reader._open([session_id], cursors={sid: cursor(sid) for sid in dict.fromkeys(wanted)})
          if getattr(reader, 'remote', False) else reader._open([session_id]))
    db.row_factory = sqlite3.Row
    used = folded = 0
    def budget(raw):
        nonlocal used
        # An ASCII str has exactly one UTF-8 byte per character.
        used += (len(raw) if isinstance(raw, (bytes, bytearray)) else (len(raw) if raw.isascii() else len(raw.encode())) if isinstance(raw, str)
                 else len(json.dumps(raw).encode()))
        # a remote v2 export assembles one session from many bounded responses: its bound, not one response's
        if used > getattr(reader, 'max_assembled_bytes', reader.max_bytes):
            raise OwnerExportError('snapshot_byte_budget')
        return raw
    def kv(key):
        row = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
        return budget(row['value']) if row else None
    def session_row(sid):
        value = db.execute('SELECT * FROM session_v2 WHERE id=?', (sid,)).fetchone()
        if value is None:
            return None
        result = dict(value)
        budget(result)
        for k in ('metadata','model','fork_boundary','permission','revert'):
            if isinstance(result.get(k), str):
                result[k] = json.loads(result[k])
        return result
    scope_revisions = {}
    def scope_admission(observed):
        proof = (observed or {}).get('proof') or {}
        reference = proof.get('scope_admission')
        if reference is None:
            return False  # Historical initial bindings retain their existing semantics.
        directory = observed.get('directory')
        if not isinstance(directory,str) or not isinstance(reference,dict) or set(reference)!={'key','sha256'}:
            raise OwnerExportError('owner_scope_revision_binding_invalid')
        prefix = f"owner-scope/v1/{reader.epoch['epoch_id']}/{digest_bytes(directory.encode())}/entry/"
        current = reference; newest = None
        for _ in range(256):
            key, expected = current.get('key'), current.get('sha256')
            if not isinstance(key,str) or not re.fullmatch(re.escape(prefix)+r'[0-9]{16}',key) or not isinstance(expected,str) or not HEX.fullmatch(expected):
                raise OwnerExportError('owner_scope_revision_binding_invalid')
            if key not in scope_revisions:
                raw = kv(key)
                if raw is None:raise OwnerExportError('owner_scope_revision_missing')
                scope_revisions[key] = (digest_bytes(raw.encode()),json.loads(raw))
            actual, value = scope_revisions[key]
            revision = value.get('revision')
            binding = value.get('binding') or {}
            if (actual!=expected or value.get('schema')!='opencode.owner-scope-revision/v1'
                    or value.get('memory_epoch')!=reader.epoch or value.get('directory')!=directory
                    or not reader.initial_bindings_sha256
                    or value.get('initial_bindings_sha256')!=reader.initial_bindings_sha256
                    or type(revision) is not int or not 1<=revision<=256 or key!=prefix+str(revision).zfill(16)
                    or type(value.get('observed_at_ms')) is not int or value['observed_at_ms']<reader.epoch['t0_unix_ms']
                    or not isinstance(value.get('helper_manifest_sha256'),str) or not HEX.fullmatch(value['helper_manifest_sha256'])):
                raise OwnerExportError('owner_scope_revision_integrity')
            if newest is None:
                newest=value
                git=binding.get('git') or {}
                if (binding.get('scope')!=observed.get('scope') or binding.get('owner_project_id')!=proof.get('owner_project_id')
                        or (git.get('kind')=='none' and proof.get('kind')!='owner_non_git_observation')
                        or (git.get('kind')=='git' and (proof.get('kind')!='owner_git_head_observation'
                            or git.get('directory')!=proof.get('gitdir') or git.get('head')!=proof.get('head')))
                        or git.get('kind') not in ('git','none')):
                    raise OwnerExportError('owner_scope_revision_observation_mismatch')
            previous=value.get('previous')
            if previous is None:
                if revision!=1:raise OwnerExportError('owner_scope_revision_gap')
                return True
            if not isinstance(previous,dict) or set(previous)!={'key','sha256'} or previous.get('key')!=prefix+str(revision-1).zfill(16):
                raise OwnerExportError('owner_scope_revision_gap')
            current=previous
        raise OwnerExportError('owner_scope_revision_budget')

    rows = {}
    def fold(sid):
        """Fold the entries this page carries; True when it reaches its head."""
        nonlocal folded
        page = reader._page_of(sid)
        if page is not None and not page['present']:
            folds.setdefault(sid, None)
            return False
        # Message rows are bounded first: an over-budget session is refused before its journal is read.
        actual = []
        if lean:
            rows[sid] = None
            count, total = db.execute(f'SELECT count(*),coalesce(sum({OCTETS}),0) FROM session_message WHERE session_id=?', (sid,)).fetchone()
            if count > reader.max_rows:
                raise OwnerExportError('snapshot_row_budget')
            nonlocal used
            used += total
            if used > getattr(reader, 'max_assembled_bytes', reader.max_bytes):
                raise OwnerExportError('snapshot_byte_budget')
        # Unchanged rows keep their parsed object across reads (remote_owner.cached_row): the per-row passes below and
        # in the bridge recognise them by identity instead of parsing, walking and hashing the whole session again.
        cached_row = getattr(reader, 'cached_row', None) if not lean else None
        if cached_row is not None:
            total = db.execute(f'SELECT coalesce(sum({OCTETS}),0) FROM session_message WHERE session_id=?', (sid,)).fetchone()[0]
            if not reader.rows_fit(sid, total):
                cached_row = None
        for row in () if lean else db.execute('SELECT id,session_id,type,seq,time_created,time_updated,data FROM session_message WHERE session_id=? ORDER BY seq LIMIT ?',
                              (sid, reader.max_rows + 1)):
            if len(actual) >= reader.max_rows:
                raise OwnerExportError('snapshot_row_budget')
            raw = budget(row['data'])
            actual.append(cached_row(sid, dict(row), raw) if cached_row is not None else {**dict(row), 'data': json.loads(raw)})
        rows[sid] = actual
        prefix = f"owner-evidence/v2/{reader.epoch['epoch_id']}/{sid}/"
        head = json.loads(kv(prefix + 'head') or '{}')
        key = _cache_key(sid, head, reader.epoch)
        known = folds.get(sid)
        if known is None or known[0] != key:
            cached = None if collect else reader._cached_fold(sid, key)
            # A consumer behind this fold gets the entries it passed from the fold's recent
            # window; beyond that window the session is replayed from its first entry.
            window = cached.window(consumer.after(sid)) if cached is not None else None
            if window is None:
                cached = None
            keep = collect or getattr(reader, 'lean_off', False)
            state = cached.copy() if cached and not keep else _Fold(head.get('trust_state', 'LEGACY_QUARANTINED'), session_row(sid), keep_rows=keep)
            if page is not None and page.get('after', 0) > state.revision:
                # The export starts beyond this fold: the fold it was asked from is not one this read can use. Asking again
                # would ask from that fold again, and a session whose cached fold has another key looped to the page limit,
                # 16 386 owner requests per sync, and ended in a gap (2026-11-06).
                _forget_fold(reader, sid)
                raise _WholeJournal(sid)
            for record in window or ():
                _deliver(consumer, sid, record)
            folds[sid] = known = (key, state)
        state = known[1]
        if page is not None and state.acp_keys:
            if page.get('after', 0) > 0 and getattr(reader, '_acp_paged', None) is not True:
                checks = [c for c in reader._remote_acp_checks if c.get('session_id') == sid]
                reader._acp_paged = any(c.get('entry_fingerprints', [])[:len(state.acp_keys)] == state.acp_keys for c in checks)
                if not reader._acp_paged:
                    raise _WholeJournal(sid)
            if page.get('after', 0) == 0 and not page['complete'] and reader._acp_paged is False:
                raise OwnerExportError('owner_material_byte_budget')
        if head and head.get('epoch') != reader.epoch:
            raise OwnerExportError('owner_journal_epoch_mismatch')
        observation = head.get('scope_observation') or {}
        while True:
            # Entry keys carry a fixed-width revision: the first key after this fold's head.
            start = prefix + 'entry/' + (str(state.revision + 1).zfill(16) if state.revision else '')
            count = 0
            # As bytes for a lean read: text is one to four bytes per character, for the widest character it holds.
            for row in db.execute(('SELECT CAST(value AS BLOB) AS value' if lean else 'SELECT value') + ' FROM kv WHERE key>=? AND key<? ORDER BY key LIMIT ?',
                                  (start, prefix+'entry0', LOCAL_JOURNAL_BATCH)):
                count += 1
                folded += 1
                if folded > reader.max_journal:
                    raise OwnerExportError('snapshot_journal_budget')
                _fold_entry(reader, sid, state, budget(row['value']), observation, consumer)
            if count < LOCAL_JOURNAL_BATCH:
                break
        return page is None or page['complete']

    def finish(sid):
        """The original final checks against this page's head, rows, frames and sequence."""
        key, state = folds[sid]
        session = session_row(sid)
        prefix = f"owner-evidence/v2/{reader.epoch['epoch_id']}/{sid}/"
        head = json.loads(kv(prefix + 'head') or '{}')
        sequence = db.execute('SELECT seq FROM event_sequence WHERE aggregate_id=?', (sid,)).fetchone()
        event_seq = sequence['seq'] if sequence else -1
        frames_raw = kv('session-frames/' + sid)
        frames = json.loads(frames_raw or 'null')
        actual = rows[sid]
        projected, rows_seen = None, 0
        row_recovered, row_excluded = [], []
        observation = head.get('scope_observation') or {'status':'UNATTESTED','scope':None,'directory':(session or {}).get('directory')}
        gaps = list(state.gaps)
        if not head:
            gaps.append({'code':'owner_epoch_journal_not_started'})
        privacy_inputs = []
        if state.acp_pending: gaps.append({'code':'owner_acp_coverage_intent_unresolved'})
        if state.acp_history:
            try:
                if reader.acp_reader is None: raise OwnerExportError('acp_helper_unconfigured')
                reader.acp_reader.verify_history(state.acp_history, fingerprint=tuple(state.acp_keys))
                # A CAS source must resolve to an actual owner row in this journal.
                # External/review origins need explicit ancestry export first.
                packed = getattr(state, 'acp_packed', None) or [None] * len(state.acp_history)
                for capture_sha, coverage, kept in zip(state.acp_keys, state.acp_history, packed):
                    raws = []
                    if kept == 'judged':
                        for original in coverage.get('originals') or []:
                            if (original.get('source') or {}).get('messageID') not in state.provenance:
                                gaps.append({'code':'acp_original_owner_unresolved'})
                        continue
                    for original in coverage.get('originals') or []:
                        if (original.get('source') or {}).get('messageID') not in state.provenance:
                            gaps.append({'code':'acp_original_owner_unresolved'})
                        if kept is None:
                            raws.append(original['raw_json'])
                    if isinstance(kept, dict):
                        privacy_inputs.append(PrivacyRef.from_material(kept['identity'], kept['material_refs'], state.acp_materials, capture_sha))
                    elif kept is not None and kept[1]:
                        privacy_inputs.append(PrivacyRef.from_packed(kept[0], kept[1], capture_sha))
                    elif raws:
                        privacy_inputs.append(PrivacyRef(raws, capture_sha))
            except (OwnerExportError,OSError,ValueError,KeyError,subprocess.TimeoutExpired):
                gaps.append({'code':'acp_cas_history_not_bound'})
        if state.compressed and not state.acp_history:
            gaps.append({'code':'acp_cas_history_not_bound'})
        if head and (state.previous != head.get('sha256') or state.revision != head.get('revision')):
            raise OwnerExportError('owner_journal_head_integrity')
        if head and state.prior_frames != digest_bytes((frames_raw or 'null').encode()):
            gaps.append({'code':'owner_frames_outside_journal'})
        if lean:
            table, projected, rows_seen = _lean_rows(reader, db, sid, state, session, consumer, gaps, row_excluded)
            deliver = getattr(consumer, 'row_verdict', None)
            if deliver is not None:
                for verdict in state.acp_verdicts.values():
                    deliver(sid, verdict)
            for rid in state.placeholders:
                gaps.append({'code': 'owner_projection_placeholder_unresolved', 'message_id': rid})
            actual = []
        elif state.placeholders:
            # rows only a checkpoint attests: their content is the delivered table row,
            # admitted against the attested hash; anything else is explicit
            delivered = {row['id']: row for row in actual}
            for rid, expected in list(state.placeholders.items()):
                candidate = delivered.get(rid)
                if candidate is not None and digest_bytes(_canonical_row(candidate).encode()) == expected:
                    state.replay[rid] = _held(state, candidate)
                    state.placeholders.pop(rid)
                else:
                    gaps.append({'code': 'owner_projection_placeholder_unresolved', 'message_id': rid})
        if not lean:
            digest_of = getattr(reader, 'row_digest', None) if not state.keep_rows else None
            table = {row['id']: digest_of(row) if digest_of else _held(state, row) for row in actual}
            rows_seen = len(actual)
        if state.trust_state == 'TRUSTED_POST_T0' and state.replay != table:
            gaps.append({'code':'owner_projection_outside_journal'})
        if not reader.scope_current(observation):
            gaps.append({'code':'owner_current_scope_unattested'})
        # Cached journal replay never caches a scope grant. Verify referenced raw
        # chains again against this snapshot, including historical observations.
        for observed in state.observations.values():
            scope_admission(observed)
        dynamic_scope_verified=scope_admission(observation)
        # Native deletion removes event_sequence after the atomic observer has
        # recorded the terminal event. Only that verified terminal tombstone
        # can explain an absent sequence row; missing live cursors still deny.
        terminal = state.terminal
        event = terminal.get('event') or {}
        durable = event.get('durable') or {}
        deleted = (session is None and not rows_seen and not state.replay
                   and state.trust_state == terminal.get('trust_state') == 'TRUSTED_POST_T0'
                   and terminal.get('event_type') == 'session.deleted'
                   and terminal.get('after_session', False) is None
                   and (terminal.get('before_session') or {}).get('id') == sid
                   and event.get('type') == 'session.deleted'
                   and event.get('id') == terminal.get('event_id')
                   and isinstance(event.get('id'), str) and bool(event['id'])
                   and (event.get('data') or {}).get('sessionID') == sid
                   and durable.get('aggregateID') == sid and durable.get('version') == 2
                   and type(durable.get('seq')) is int and durable['seq'] >= 0
                   and type(head.get('event_seq')) is int and type(terminal.get('event_seq')) is int
                   and durable['seq'] == terminal.get('event_seq') == state.prior_seq == head.get('event_seq')
                   and terminal.get('event_seq_before') + 1 == state.prior_seq)
        if head and head.get('event_seq') != event_seq:
            if not (sequence is None and deleted and not gaps):
                gaps.append({'code':'owner_journal_behind_projection'})
        if session is None and not deleted:
            gaps.append({'code':'owner_session_unresolved'})
        privacy_inputs.extend([session, frames, *([] if lean else [actual])])
        recovered, excluded = row_recovered, [*state.excluded, *row_excluded]
        for item in getattr(state, 'acp_recovered', ()):
            privacy_inputs.append(budget(item))
        gaps.extend(state.privacy_gaps)
        for item in privacy_inputs:
            if item is actual:
                _privacy_material_rows(actual, reader, gaps, recovered, excluded)
            else:
                _privacy_material(item, reader, gaps, recovered, excluded=excluded)
        for item in recovered:
            budget(item)
        privacy_inputs.extend(recovered)
        gaps.extend({'code':'cross_task_origin_unresolved'} for _ in range(state.unresolved))
        if collect:
            entries = consumer.entries.get(sid, [])
            for item in consumer.recovered_items.get(sid, []):
                budget(item)
            privacy_inputs = [*entries, *privacy_inputs[:-len(recovered) or None],
                              *consumer.recovered_items.get(sid, []), *recovered]
        else:
            reader._store_fold(key, state.copy())
        return {'schema':2,'epoch':reader.epoch,'session_id':sid,'session':session,'last_session':state.last_session,
                'deleted':deleted,'trust_state':state.trust_state,'message_rows':actual,
                'mutations':consumer.mutations.get(sid, []) if collect else None,
                'row_provenance':state.provenance,'journal':consumer.entries.get(sid, []) if collect else None,
                'frames':frames,'privacy_inputs':privacy_inputs,'coverage_reconciliations':list(state.reconciled_coverage_gaps),
                'scope_observation':observation,'native_scope_admission_verified':dynamic_scope_verified,'gaps':gaps,'source_gaps':gaps,
                'privacy_excluded':excluded,'parent_refs':set(state.parent_refs),
                'watermark':{'event_seq':event_seq,'journal_revision':head.get('revision'),
                             'journal_head_sha256':head.get('sha256'),'projection_sha256':(projected if lean else reader.projection_digest(session, actual)
                                 if hasattr(reader, 'projection_digest') else _json_digest({'session':session,'messages':actual})),
                             'frames_sha256':digest_bytes((frames_raw or 'null').encode())}}

    def parents(value):
        owner = value.get('session') or value.get('last_session') or {}
        return {p for p in (owner.get('parent_id'), owner.get('fork_session_id')) if p} | value['parent_refs']

    try:
        db.execute('PRAGMA query_only=1')
        db.execute('BEGIN')
        complete = fold(session_id)
        if not complete:
            return None
        result = finish(session_id)
        seen = {session_id}
        pending = [(sid,(session_id,)) for sid in parents(result)]
        ancestors, ordered, whole = [], [], not bool(result['gaps'])
        while pending:
            sid, lineage = pending.pop()
            if sid in lineage:
                result['gaps'].append({'code':'owner_ancestor_cycle'});whole=False;continue
            if sid in seen:
                continue
            if len(seen) >= reader.max_ancestors:
                raise OwnerExportError('ancestor_depth_budget')
            seen.add(sid)
            if not fold(sid):
                complete = False
                continue
            value = finish(sid)
            ordered.append(sid)
            if value['trust_state'] != 'TRUSTED_POST_T0':
                value['gaps'].append({'code':'legacy_ancestor_quarantined'})
                result['trust_state'] = 'LEGACY_QUARANTINED'
            if value['deleted']:
                value['gaps'].append({'code':'ancestor_tombstoned'})
            if value['scope_observation'].get('scope') != result['scope_observation'].get('scope'):
                value['gaps'].append({'code':'ancestor_scope_mismatch'})
            ancestors.append({k:value[k] for k in ('session_id','watermark','scope_observation','trust_state','gaps','deleted')})
            result['privacy_inputs'].extend(value['privacy_inputs'])
            result['privacy_excluded'].extend(value['privacy_excluded'])
            result['gaps'].extend(value['gaps'])
            whole = whole and not bool(value['gaps'])
            pending.extend((p,(*lineage,sid)) for p in parents(value))
        if not complete:
            return None
        if not collect:
            reader._remember_ancestors(session_id, ordered)
        result.pop('parent_refs')
        if collect:
            result['mutations'] = consumer.mutations.get(session_id, [])
        result.update(ancestors=ancestors,ancestry_privacy_complete=whole and not bool(result['gaps']),
                      privacy_complete=whole and not bool(result['gaps']),
                      consistent=True,observed_at=time.time(),privacy_admission_required=True)
        db.rollback()
        return result
    finally:
        db.close()
