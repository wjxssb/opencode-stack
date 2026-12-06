"""Production canonical evidence store + durable outbox (SQLite WAL, synchronous=FULL).

One database holds immutable canonical evidence, source cursors, explicit gaps,
lineage, tombstones, session state, composed episodes and the delivery queue,
so that "records + cursor" and "records + queued deliveries" commit atomically.

Delivery protocol (at-least-once, ambiguity is explicit):
  pending/retry --claim--> inflight --mark_dispatching--> (remote call)
     --ack--> acked | --fail--> retry | deadletter | quarantined
An inflight lease that expires AFTER dispatch started is quarantined (remote
outcome unknown) and only an explicit reconcile() releases it.
"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

APPLICATION_ID = 0x454D454D  # "EMEM"
SCHEMA_VERSION = 3


class StoreError(Exception):
    pass


class IdentityConflict(StoreError):
    pass


class LeaseConflict(StoreError):
    pass


def jdump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return sha256(jdump(value).encode("utf-8", "surrogatepass")).hexdigest()


def scope_key(record_or_scope) -> str:
    from .scope import FIELDS
    s = record_or_scope.as_dict() if hasattr(record_or_scope, "as_dict") else record_or_scope
    return digest([s.get(field) for field in FIELDS])[:32]


_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS admission(
        session_id TEXT PRIMARY KEY, scope_json TEXT NOT NULL, owner_revision TEXT NOT NULL,
        privacy_epoch INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
        counts_json TEXT NOT NULL, updated_at REAL NOT NULL, trust_epoch_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS evidence(
        evidence_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, record_json TEXT NOT NULL,
        created_at REAL NOT NULL, last_seen_at REAL NOT NULL,
        scope_key TEXT NOT NULL, project_id TEXT NOT NULL, trust_domain TEXT NOT NULL,
        session_id TEXT NOT NULL, source_system TEXT NOT NULL, source_record_id TEXT NOT NULL,
        evidence_class TEXT NOT NULL, event_type TEXT NOT NULL, event_time TEXT, independent INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS ev_scope_time ON evidence(scope_key, event_time)",
    "CREATE INDEX IF NOT EXISTS ev_session ON evidence(session_id, event_time)",
    "CREATE INDEX IF NOT EXISTS ev_source ON evidence(source_system, source_record_id)",
    "CREATE INDEX IF NOT EXISTS ev_class ON evidence(evidence_class)",
    "CREATE INDEX IF NOT EXISTS ev_session_type ON evidence(session_id, event_type, event_time)",
    """CREATE TABLE IF NOT EXISTS observations(
        receipt_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, evidence_id TEXT NOT NULL REFERENCES evidence(evidence_id),
        observation_hash TEXT NOT NULL, cursor_json TEXT NOT NULL, created_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS streams(
        stream_id TEXT PRIMARY KEY, cursor_json TEXT NOT NULL, state_json TEXT NOT NULL DEFAULT '{}',
        sequence_semantics TEXT NOT NULL, updated_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS gaps(
        gap_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, code TEXT NOT NULL, report_json TEXT NOT NULL,
        state TEXT NOT NULL, resolution_json TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS gap_state ON gaps(state, code)",
    """CREATE TABLE IF NOT EXISTS lineage(
        child_ref TEXT NOT NULL, parent_ref TEXT NOT NULL, kind TEXT NOT NULL, detail_json TEXT NOT NULL,
        created_at REAL NOT NULL, PRIMARY KEY(child_ref, parent_ref, kind))""",
    "CREATE INDEX IF NOT EXISTS lineage_parent ON lineage(parent_ref)",
    """CREATE TABLE IF NOT EXISTS tombstones(
        target_ref TEXT PRIMARY KEY, tombstone_evidence_id TEXT, reason TEXT NOT NULL, created_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS sessions(
        session_id TEXT PRIMARY KEY, scope_key TEXT NOT NULL, directory TEXT NOT NULL, parent_id TEXT,
        fork_parent TEXT, info_json TEXT NOT NULL, time_updated INTEGER, captured_updated INTEGER,
        backfill_cursor TEXT, backfill_done INTEGER NOT NULL DEFAULT 0, known_messages_json TEXT NOT NULL DEFAULT '{}',
        deleted_at REAL, last_capture_at REAL)""",
    """CREATE TABLE IF NOT EXISTS episodes(
        episode_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, scope_key TEXT NOT NULL, closing_ref TEXT NOT NULL,
        revision TEXT NOT NULL, event_time TEXT, outcome TEXT, member_ids_json TEXT NOT NULL, doc_json TEXT NOT NULL,
        status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS ep_session ON episodes(session_id)",
    "CREATE INDEX IF NOT EXISTS ep_scope ON episodes(scope_key, event_time)",
    """CREATE TABLE IF NOT EXISTS deliveries(
        delivery_id TEXT PRIMARY KEY, lane TEXT NOT NULL, action TEXT NOT NULL, document_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL, body_json TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        available_at REAL NOT NULL, worker_id TEXT, lease_token TEXT, lease_until REAL, dispatch_started_at REAL,
        last_error TEXT, receipt_json TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS delivery_ready ON deliveries(state, available_at)",
    "CREATE INDEX IF NOT EXISTS delivery_doc ON deliveries(document_id)",
    """CREATE TABLE IF NOT EXISTS reconciliations(
        reconciliation_id TEXT PRIMARY KEY, delivery_id TEXT NOT NULL, delivered INTEGER NOT NULL,
        detail_json TEXT NOT NULL, created_at REAL NOT NULL)""",
]


def _without_origin(record):
    """A record as its identity sees it. Where a record came from in the code is what a source stated when it was captured (canonical._code_origin): one seen again by a
    release that knows more or less of that is the same record, and what was stored stands. So is what capture stated of its file items (canonical._media_identity)."""
    return {k: v for k, v in record.items() if k not in ("recorded_at", "code_origin", "media_identity")}


class Store:
    def __init__(self, path, *, readonly: bool = False, max_attempts: int = 6,
                 backoff_seconds: float = 30.0, max_backoff_seconds: float = 3600.0, strict_identity: bool = True):
        self.path = Path(path)
        self.readonly = readonly
        self.max_attempts, self.backoff, self.max_backoff = max_attempts, backoff_seconds, max_backoff_seconds
        self.strict_identity = strict_identity
        self._lock = threading.RLock()
        for target in (self.path, *(Path(str(self.path) + s) for s in ("-wal", "-shm", "-journal"))):
            if target.is_symlink():
                raise StoreError("store database and sidecars must not be symlinks")
        if readonly:
            if not self.path.exists():
                raise StoreError("store does not exist")
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=10,
                                      isolation_level=None, check_same_thread=False)
            self.db.execute("PRAGMA query_only=1")
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fresh = not self.path.exists()
            self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            if fresh:
                os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        app = self.db.execute("PRAGMA application_id").fetchone()[0]
        tables = self.db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        if (tables and app != APPLICATION_ID) or app not in (0, APPLICATION_ID):
            self.db.close()
            raise StoreError("refusing a database not owned by engineering memory")
        self.db.execute("PRAGMA busy_timeout=30000")
        if readonly:
            return
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            self.db.close()
            raise StoreError(f"unsupported store schema {version}; run the migration tool")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        with self.tx():
            for statement in _SCHEMA:
                self.db.execute(statement)
            self.db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.db.execute("INSERT OR IGNORE INTO meta VALUES('created_at', ?)", (str(time.time()),))

    # ------------------------------------------------------------------ basics
    @contextmanager
    def tx(self):
        if self.readonly:
            raise StoreError("read-only store")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            else:
                self.db.execute("COMMIT")

    def close(self):
        with self._lock:
            self.db.close()

    def q(self, sql, args=()):
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def meta(self, key, default=None):
        row = self.q("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(row[0][0]) if row else default

    def set_meta(self, key, value, db=None):
        (db or self.db).execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (key, jdump(value)))

    def bind_privacy_namespace(self, instance, epoch, *, verify_only=False):
        """Never append candidate policy-v2 capture into an old/unbound corpus."""
        if epoch != 2 or not instance or instance in ('engmem-prod-1','engmem-qual'):
            raise StoreError('fresh_privacy_v2_configuration_required')
        actual=(self.meta('service_instance_id'), self.meta('privacy_epoch'))
        if actual==(instance,epoch):return
        if verify_only or actual!=(None,None):
            raise StoreError('privacy_namespace_identity_mismatch')
        if any(self.q(f'SELECT count(*) FROM {table}')[0][0] for table in ('evidence','sessions','deliveries')):
            raise StoreError('nonempty_unbound_corpus_requires_isolated_rebuild')
        with self.tx() as db:
            self.set_meta('service_instance_id',instance,db)
            self.set_meta('privacy_epoch',epoch,db)

    def admission(self, session_id):
        rows = self.q('SELECT * FROM admission WHERE session_id=?', (session_id,))
        if not rows: return None
        row = dict(rows[0])
        row['scope'] = json.loads(row.pop('scope_json'))
        row['counts'] = json.loads(row.pop('counts_json'))
        return row

    def trusted_epoch(self):
        from .epoch import validate
        receipt=self.meta('trusted_epoch')
        return validate(receipt) if receipt else None

    def bind_trusted_epoch(self, receipt, *, verify_only=False):
        from .epoch import validate
        validate(receipt)
        prior=self.trusted_epoch()
        if prior==receipt:return
        if prior or verify_only:raise StoreError('trusted_epoch_identity_mismatch')
        if any(self.q(f'SELECT count(*) FROM {table}')[0][0] for table in ('evidence','sessions','deliveries','admission')):
            raise StoreError('trusted_epoch_requires_fresh_store')
        with self.tx() as db:self.set_meta('trusted_epoch',receipt,db)

    def record_trusted(self, record):
        from .epoch import record_trusted
        receipt=self.trusted_epoch()
        if not receipt or not record_trusted(record,receipt):return False
        promotion=record.get('promotion') or {}
        if record.get('trust_status')=='VALIDATED_PROMOTION':
            validation=self.get(promotion.get('validation_evidence_id'))
            if (not validation or not record_trusted(validation,receipt) or not validation.get('independent')
                    or validation.get('evidence_class') not in ('USER_STATEMENT','TOOL_RESULT','HOST_OBSERVATION')
                    or self.tombstoned([validation['evidence_id'],'session:'+validation['canonical_session_id']])):return False
        return True

    def set_admission(self, db, session_id, scope, revision, epoch, state, reason, counts=None, *, trust_epoch_id=None):
        if epoch != 2 or state not in ('CURRENT','LAGGING','GAP','QUARANTINED','UNAVAILABLE'):
            raise StoreError('invalid_privacy_admission')
        db.execute('INSERT INTO admission VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET '
                   'scope_json=excluded.scope_json,owner_revision=excluded.owner_revision,privacy_epoch=excluded.privacy_epoch,'
                   'state=excluded.state,reason=excluded.reason,counts_json=excluded.counts_json,updated_at=excluded.updated_at,'
                   'trust_epoch_id=excluded.trust_epoch_id',
                   (session_id,jdump(scope),revision,epoch,state,reason,jdump(counts or {}),time.time(),trust_epoch_id))

    # --------------------------------------------------------------- evidence
    def put_records(self, db, stream_id, records, cursor=None, now=None) -> dict:
        """Insert normalized records inside the caller's transaction."""
        now = now or time.time()
        inserted = duplicates = 0
        cursor_json = jdump(cursor)
        for r in records:
            from .canonical import validate
            validate(r)
            if self.trusted_epoch() and not self.record_trusted(r):
                raise StoreError('untrusted_record_cannot_enter_epoch_store')
            eid = r["evidence_id"]
            immutable = {k: v for k, v in r.items() if k != "recorded_at"}
            chash = digest(immutable)
            row = db.execute("SELECT content_hash, record_json FROM evidence WHERE evidence_id=?", (eid,)).fetchone()
            if row:
                if row[0] != chash and digest(_without_origin(json.loads(row[1]))) != digest(_without_origin(r)):
                    # A privacy-policy revision is not permission to keep an old
                    # unsafe record and advance capture. Migration/reconciliation
                    # must be explicit; the normal production path fails closed.
                    prior = json.loads(row[1])
                    kind = ("normalization_drift" if (prior.get("producer_version"), (prior.get("privacy") or {}).get("policy")) !=
                            (r.get("producer_version"), (r.get("privacy") or {}).get("policy")) else "identity_conflict")
                    if self.strict_identity:
                        raise IdentityConflict(f"{kind}: {eid}")
                    self.add_gap(db, stream_id, {"code": kind, "evidence_id": eid, "stored_hash": row[0], "observed_hash": chash})
                duplicates += 1
                db.execute("UPDATE evidence SET last_seen_at=? WHERE evidence_id=?", (now, eid))
                continue
            db.execute("INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                eid, chash, jdump(r), now, now, scope_key(r), r["project_id"], r["trust_domain"],
                r["canonical_session_id"], r["source_system"], r["source_record_id"], r["evidence_class"],
                r["event_type"], r.get("event_time"), int(bool(r.get("independent")))))
            db.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?)",
                       (digest([stream_id, eid, chash]), stream_id, eid, chash, cursor_json, now))
            self.add_lineage(db, eid, 'session:' + r['canonical_session_id'], 'session_member')
            if r.get('trust_epoch_id') and r.get('message_id'):
                locator = ':'.join(['owner',r['trust_epoch_id'],r['canonical_session_id'],r['message_id'],r['source_hash']])
                self.add_lineage(db, locator, eid, 'owner_locator')
            for parent in r.get("derived_from") or []:
                self.add_lineage(db, eid, parent, 'derived_from')
            for parent in (r.get('lineage') or {}).get('runtime_inputs') or []:
                self.add_lineage(db,eid,parent,'runtime_input')
            for target in (r.get("tombstones") or []):
                self.add_tombstone(db, target, eid, r['event_type'])
            inserted += 1
        return {"inserted": inserted, "duplicates": duplicates}

    def add_gap(self, db, stream_id, report, now=None):
        now = time.time() if now is None else now
        encoded = jdump(report)
        # A resolved occurrence remains immutable history. The same observed
        # failure later is a new open occurrence, not an ignored INSERT against
        # the resolved ID. Repeated observations of an open one still dedupe.
        previous = db.execute("SELECT gap_id,state FROM gaps WHERE stream_id=? AND report_json=?",
                              (stream_id, encoded)).fetchall()
        opened = next((row[0] for row in previous if row[1] == 'open'), None)
        if opened is not None:
            return opened
        base = digest([stream_id, report])
        gid = digest([base, 'recurrence', len(previous)]) if previous else base
        db.execute("INSERT INTO gaps VALUES (?,?,?,?,'open',NULL,?,?)",
                   (gid, stream_id, report.get("code") or report.get("kind") or "unknown", encoded, now, now))
        return gid

    def resolve_gap(self, db, gap_id, resolution):
        db.execute("UPDATE gaps SET state='resolved', resolution_json=?, updated_at=? WHERE gap_id=?",
                   (jdump(resolution), time.time(), gap_id))

    def add_lineage(self, db, child, parent, kind, detail=None):
        db.execute("INSERT OR IGNORE INTO lineage VALUES (?,?,?,?,?)", (child, parent, kind, jdump(detail or {}), time.time()))
        dead = db.execute('SELECT tombstone_evidence_id,reason FROM tombstones WHERE target_ref=?', (parent,)).fetchone()
        if dead:
            self.add_tombstone(db, child, dead[0], 'ancestor_deleted:' + dead[1])

    def add_tombstone(self, db, target, tombstone_id, reason):
        # UNION makes cycles finite. Later descendants inherit the marker in
        # add_lineage, so insertion order cannot resurrect a deleted source.
        refs = [row[0] for row in db.execute('WITH RECURSIVE descendants(ref) AS '
            '(SELECT ? UNION SELECT l.child_ref FROM lineage l JOIN descendants d ON l.parent_ref=d.ref) '
            'SELECT ref FROM descendants', (target,))]
        now = time.time()
        for ref in refs:
            db.execute('INSERT OR IGNORE INTO tombstones VALUES (?,?,?,?)', (ref, tombstone_id, reason, now))
            if not ref.startswith('episode:'):
                continue
            _, eid, rev = ref.split(':', 2)
            row = db.execute('SELECT closing_ref FROM episodes WHERE episode_id=? AND revision=? AND status<>?',
                             (eid, rev, 'deleted')).fetchone()
            if not row:
                continue
            record = self.get(row[0])
            if not record:
                raise StoreError('episode_delete_scope_unproven')
            from .scope import FIELDS
            scope = {key: record[key] for key in FIELDS}
            db.execute("UPDATE episodes SET status='deleted',updated_at=? WHERE episode_id=?", (now, eid))
            for lane, document in (('episodes', eid), ('claims', eid + ':claim')):
                self.enqueue(db, lane, 'delete', document, {'document_id':document, 'scope':scope,
                    'reason':reason, 'trust_epoch_id':record.get('trust_epoch_id')})
        return set(refs)

    def supersede(self, db, previous, current, observed_at_ms):
        self.add_lineage(db, current, previous, 'supersedes', {'valid_from_ms':observed_at_ms})

    def live_at(self, evidence_id, at):
        """An overwritten row is historical before its owner-attested replacement.

        Deletion is stronger and always checked separately by callers.
        """
        for row in self.q("SELECT detail_json FROM lineage WHERE parent_ref=? AND kind='supersedes'", (evidence_id,)):
            since = json.loads(row[0]).get('valid_from_ms')
            if type(since) is not int or since / 1000 <= at:
                return False
        return True

    def get(self, evidence_id):
        row = self.q("SELECT evidence_id,content_hash,record_json FROM evidence WHERE evidence_id=?", (evidence_id,))
        return self._verified_record(row[0]) if row else None

    @staticmethod
    def _verified_record(row):
        """Authenticate stored immutable bytes before any provenance is consumed.

        content_hash here is the database column covering the *entire* immutable
        record; the JSON content_hash covers only the redacted body.
        """
        from .canonical import validate
        try:
            record = json.loads(row[2])
            if record.get("evidence_id") != row[0] or digest({k: v for k, v in record.items() if k != "recorded_at"}) != row[1]:
                raise ValueError("immutable digest mismatch")
            validate(record)
            return record
        except (ValueError, KeyError, TypeError, AttributeError):
            raise IdentityConflict("stored_record_integrity_mismatch:" + str(row[0])) from None

    def get_many(self, ids, *, max_record_bytes=None):
        out = {}
        ids = list(ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            bound = " AND length(CAST(record_json AS BLOB))<=?" if max_record_bytes is not None else ""
            args = [*chunk, max_record_bytes] if max_record_bytes is not None else chunk
            for row in self.q(f"SELECT evidence_id, content_hash, record_json FROM evidence WHERE evidence_id IN ({','.join('?' * len(chunk))})" + bound, args):
                out[row[0]] = self._verified_record(row)
        return out

    def evidence_with_prefix(self, prefix, limit=2):
        """Ids of the evidence whose hash starts so (a cited short id): enough to tell one from several, by the key's index."""
        low = "ev_" + prefix
        return [r[0] for r in self.q("SELECT evidence_id FROM evidence WHERE evidence_id>=? AND evidence_id<? LIMIT ?",
                                     (low, low + "g", limit))]

    def by_source(self, source_system, source_record_id):
        return [self._verified_record(r) for r in self.q(
            "SELECT evidence_id,content_hash,record_json FROM evidence WHERE source_system=? AND source_record_id=? ORDER BY created_at",
            (source_system, source_record_id))]

    def session_records(self, session_id, *, since=None):
        """A session's records in time order; ``since``: only those at or after this event time."""
        where, args = ("session_id=? AND event_time>=?", (session_id, since)) if since else ("session_id=?", (session_id,))
        return [self._verified_record(r) for r in self.q(
            f"SELECT evidence_id,content_hash,record_json FROM evidence WHERE {where} ORDER BY event_time, created_at", args)]

    def session_records_in_order(self, session_id, *, since=None, batch=64):
        """A session's records one at a time, by (event time, source record id), as episodes.turns orders them. A long session's
        records were read whole for every full composition: 1.7 GB of parsed records for 454 MB stored (2026-11-05)."""
        where, args = ("session_id=? AND event_time>=?", (session_id, since)) if since else ("session_id=?", (session_id,))
        order = sorted(tuple(row) for row in self.q(f"SELECT coalesce(event_time,''),source_record_id,created_at,evidence_id FROM evidence WHERE {where}", args))
        for start in range(0, len(order), batch):
            ids = [row[3] for row in order[start:start + batch]]
            found = {row[0]: row for row in self.q(
                f"SELECT evidence_id,content_hash,record_json FROM evidence WHERE evidence_id IN ({','.join('?' * len(ids))})", ids)}
            for evidence_id in ids:
                yield self._verified_record(found.pop(evidence_id))

    def session_message_records(self, session_id, message_id):
        """The records of one message, without reading the session's others into memory."""
        return [self._verified_record(r) for r in self.q(
            "SELECT evidence_id,content_hash,record_json FROM evidence WHERE session_id=? AND (source_record_id=? OR json_extract(record_json,'$.message_id')=?) "
            "ORDER BY event_time, created_at", (session_id, message_id, message_id))]

    def last_idle_marker(self, db, session_id, before=None):
        """(event_time, source_record_id) of the session's last live turn-closing marker, before an event time if given. A
        marker with no event time comes first: nothing can say which turns it closed, and the caller must take them all."""
        where, args = ("AND event_time<?", (session_id, before)) if before else ("", (session_id,))
        for time_, record, eid in db.execute(
                "SELECT event_time,source_record_id,evidence_id FROM evidence WHERE session_id=? AND event_type='projected_transition' "
                f"{where} AND json_extract(record_json,'$.content.type')='idle' ORDER BY event_time IS NULL DESC, event_time DESC, source_record_id DESC", args).fetchall():
            if not self.tombstoned([eid]) and self.live_at(eid, time.time()):
                return time_, record
        return None

    def newest_tombstone(self, sessions):
        """When the newest tombstone that could change these sessions was made, or None.

        add_tombstone marks every descendant through lineage, so anything derived from what was deleted carries its own
        marker, and each marker is read back to the session holding it. A marker that cannot be traced to one counts for
        every session. Rows are read once, in the order they were written, by whichever process holds this store."""
        with self._lock:
            if self.db.in_transaction:
                # Rows this transaction may yet roll back must not be remembered.
                return self.db.execute('SELECT max(created_at) FROM tombstones').fetchone()[0]
            seen = self.__dict__.setdefault('_tombstone_seen', {'rowid': 0, 'sessions': {}, 'untraced': None})
            for rowid, ref, at in self.db.execute('SELECT rowid,target_ref,created_at FROM tombstones WHERE rowid>? ORDER BY rowid',
                                                  (seen['rowid'],)).fetchall():
                seen['rowid'] = rowid
                sid = self._tombstone_session(ref)
                if sid is None:
                    seen['untraced'] = max(seen['untraced'] or at, at)
                else:
                    seen['sessions'][sid] = max(seen['sessions'].get(sid, at), at)
            found = [at for at in (seen['untraced'], *(seen['sessions'].get(sid) for sid in sessions)) if at is not None]
            return max(found) if found else None

    def _tombstone_session(self, ref):
        kind, _, rest = ref.partition(':')
        if kind == 'session':
            return rest or None
        if kind == 'owner':
            parts = rest.split(':')
            return parts[1] if len(parts) > 1 and parts[1].startswith('ses_') else None
        if kind == 'episode':
            row = self.db.execute('SELECT session_id FROM episodes WHERE episode_id=?', (rest.split(':')[0],)).fetchone()
        else:
            row = self.db.execute('SELECT session_id FROM evidence WHERE evidence_id=?', (ref,)).fetchone()
        return row[0] if row and row[0] else None

    def tombstoned(self, refs) -> set:
        refs = list(refs)
        found = set()
        for i in range(0, len(refs), 500):
            chunk = refs[i:i + 500]
            found |= {r[0] for r in self.q(f"SELECT target_ref FROM tombstones WHERE target_ref IN ({','.join('?' * len(chunk))})", chunk)}
        return found

    # ---------------------------------------------------------------- streams
    def stream(self, stream_id):
        row = self.q("SELECT cursor_json, state_json FROM streams WHERE stream_id=?", (stream_id,))
        return (json.loads(row[0][0]), json.loads(row[0][1])) if row else (None, {})

    def set_stream(self, db, stream_id, cursor, state, semantics="projection"):
        db.execute("INSERT INTO streams VALUES (?,?,?,?,?) ON CONFLICT(stream_id) DO UPDATE SET "
                   "cursor_json=excluded.cursor_json, state_json=excluded.state_json, "
                   "sequence_semantics=excluded.sequence_semantics, updated_at=excluded.updated_at",
                   (stream_id, jdump(cursor), jdump(state), semantics, time.time()))

    # --------------------------------------------------------------- sessions
    def session(self, session_id):
        row = self.q("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        if not row:
            return None
        d = dict(row[0])
        d["info"] = json.loads(d.pop("info_json"))
        d["known_messages"] = json.loads(d.pop("known_messages_json"))
        return d

    def upsert_session(self, db, session_id, *, scope_key_, directory, info, captured_updated=None,
                       known_messages=None, backfill_cursor=None, backfill_done=None, deleted_at=None):
        existing = db.execute("SELECT known_messages_json, backfill_cursor, backfill_done, captured_updated FROM sessions WHERE session_id=?",
                              (session_id,)).fetchone()
        km = jdump(known_messages) if known_messages is not None else (existing[0] if existing else "{}")
        bc = backfill_cursor if backfill_cursor is not None else (existing[1] if existing else None)
        bd = int(backfill_done) if backfill_done is not None else (existing[2] if existing else 0)
        cu = captured_updated if captured_updated is not None else (existing[3] if existing else None)
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                   "scope_key=excluded.scope_key, directory=excluded.directory, parent_id=excluded.parent_id, "
                   "fork_parent=excluded.fork_parent, info_json=excluded.info_json, time_updated=excluded.time_updated, "
                   "captured_updated=excluded.captured_updated, backfill_cursor=excluded.backfill_cursor, "
                   "backfill_done=excluded.backfill_done, known_messages_json=excluded.known_messages_json, "
                   "deleted_at=excluded.deleted_at, last_capture_at=excluded.last_capture_at",
                   (session_id, scope_key_, directory, info.get("parentID"), (info.get("fork") or {}).get("sessionID"),
                    jdump(info), _millis(info.get("time", {}).get("updated")), cu, bc, bd, km, deleted_at, time.time()))

    def live_sessions(self):
        return [dict(r) for r in self.q("SELECT session_id, scope_key, directory, time_updated, captured_updated, backfill_done FROM sessions WHERE deleted_at IS NULL")]

    # --------------------------------------------------------------- episodes
    def upsert_episode(self, db, ep):
        now = time.time()
        row = db.execute("SELECT revision, status FROM episodes WHERE episode_id=?", (ep["episode_id"],)).fetchone()
        if row and row[0] == ep["revision"]:
            revival = self.revival(ep, db) if row[1] == "deleted" else None
            if revival is None:
                return False
            db.execute("UPDATE episodes SET status='current', updated_at=? WHERE episode_id=?", (now, ep["episode_id"]))
            # A delete still queued took nothing away yet, and never will now.
            db.execute("UPDATE deliveries SET state='superseded', updated_at=? WHERE document_id IN (?,?) AND action='delete' "
                       "AND state IN ('pending','retry')", (now, ep["episode_id"], ep["episode_id"] + ":claim"))
            return revival == "redeliver"
        db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(episode_id) DO UPDATE SET "
                   "revision=excluded.revision, event_time=excluded.event_time, outcome=excluded.outcome, "
                   "member_ids_json=excluded.member_ids_json, doc_json=excluded.doc_json, status=excluded.status, "
                   "updated_at=excluded.updated_at",
                   (ep["episode_id"], ep["session_id"], ep["scope_key"], ep["closing_ref"], ep["revision"],
                    ep.get("event_time"), ep.get("outcome"), jdump(ep["member_ids"]), jdump(ep["doc"]),
                    ep.get("status", "current"), now, now))
        ref = 'episode:' + ep['episode_id'] + ':' + ep['revision']
        for parent in dict.fromkeys([*ep['member_ids'], ep['closing_ref']]):
            self.add_lineage(db, ref, parent, 'episode_member')
        return True

    def revival(self, ep, db=None):
        """What bringing back a withdrawn episode of this very revision takes (a transient GAP withdraws; 2026-11-05: 253 of
        1,124 episodes of current sessions stayed invisible with their evidence intact): None when it stays deleted, as a
        deleted session or member deletes it for good; "restore" when the engine still holds its acknowledged retain;
        "redeliver" when no delete can be proven not to have removed it."""
        db = db or self.db
        eid, revision = ep["episode_id"], ep["revision"]
        with self._lock:
            if db.execute("SELECT 1 FROM tombstones WHERE target_ref IN (?,?) LIMIT 1",
                          ("session:" + ep["session_id"], f"episode:{eid}:{revision}")).fetchone():
                return None
            retained = db.execute("SELECT max(updated_at) FROM deliveries WHERE document_id=? AND lane='episodes' AND action='retain' "
                                  "AND state='acked' AND json_extract(body_json,'$.metadata.revision')=?", (eid, revision)).fetchone()[0]
            removed = db.execute("SELECT max(updated_at) FROM deliveries WHERE document_id=? AND lane='episodes' AND action='delete' "
                                 "AND state IN ('acked','inflight','quarantined')", (eid,)).fetchone()[0]
        return "restore" if retained is not None and (removed is None or retained > removed) else "redeliver"

    def episode(self, episode_id):
        row = self.q("SELECT * FROM episodes WHERE episode_id=?", (episode_id,))
        if not row:
            return None
        d = dict(row[0])
        d["member_ids"] = json.loads(d.pop("member_ids_json"))
        d["doc"] = json.loads(d.pop("doc_json"))
        d['trust_epoch_id'] = d['doc'].get('trust_epoch_id')
        return d

    # -------------------------------------------------------------- deliveries
    def _payload_for(self, db, lane, action, document_id, body):
        """The body to enqueue: the caller's, or a new generation of it when that exact payload has run its course.

        Delivery, job and operation ids all derive from the payload, and the worker will not repeat a job that completed
        (Deliverer._prior_job_barrier), so a row reset in place would quarantine itself. A retain is enqueued only when its
        episode changed or came back, so its finished row cannot stand for it. A delete is repeated when it never ran or a
        retain was acknowledged after it (withdrawing again changes nothing otherwise)."""
        candidate, generation = body, 0
        while True:
            row = db.execute("SELECT state, updated_at FROM deliveries WHERE delivery_id=?",
                             (f"{lane}:{action}:{document_id}:{digest(candidate)[:16]}",)).fetchone()
            if row is None or row[0] in ("pending", "retry", "inflight"):
                return candidate, generation
            if action == "delete" and row[0] != "superseded" and not db.execute(
                    "SELECT 1 FROM deliveries WHERE document_id=? AND lane=? AND action='retain' AND state='acked' AND updated_at>? "
                    "LIMIT 1", (document_id, lane, row[1])).fetchone():
                return candidate, generation
            generation += 1
            candidate = {**body, "redelivery": generation}

    def enqueue(self, db, lane, action, document_id, body, now=None):
        now = now or time.time()
        body, generation = self._payload_for(db, lane, action, document_id, body)
        payload_hash = digest(body)
        did = f"{lane}:{action}:{document_id}:{payload_hash[:16]}"
        cur = db.execute("INSERT OR IGNORE INTO deliveries(delivery_id,lane,action,document_id,payload_hash,body_json,state,"
                         "available_at,created_at,updated_at) VALUES (?,?,?,?,?,?,'pending',?,?,?)",
                         (did, lane, action, document_id, payload_hash, jdump(body), now, now, now))
        if cur.rowcount:
            # A newer revision makes older unsent work for the same document obsolete.
            db.execute("UPDATE deliveries SET state='superseded', updated_at=? WHERE document_id=? AND lane=? "
                       "AND delivery_id<>? AND state IN ('pending','retry')", (now, document_id, lane, did))
            if generation and action == "retain":
                # Reconcile and crash requeue pick such rows up by their revision: they would run beside this one.
                db.execute("UPDATE deliveries SET state='superseded', updated_at=? WHERE document_id=? AND lane=? AND action='retain' "
                           "AND delivery_id<>? AND state IN ('deadletter','quarantined')", (now, document_id, lane, did))
        return did

    def claim(self, worker_id, *, lanes=None, limit=1, lease_seconds=300.0, now=None, order="fifo"):
        now = now or time.time()
        out = []
        with self.tx() as db:
            for row in db.execute("SELECT * FROM deliveries WHERE state='inflight' AND lease_until<=?", (now,)).fetchall():
                if row["dispatch_started_at"] is not None:
                    state, reason = "quarantined", "lease_expired_after_dispatch_remote_outcome_unknown"
                else:
                    state = "deadletter" if row["attempts"] >= self.max_attempts else "retry"
                    reason = "lease_expired_before_dispatch"
                db.execute("UPDATE deliveries SET state=?, last_error=?, available_at=?, updated_at=? WHERE delivery_id=?",
                           (state, reason, now, now, row["delivery_id"]))
            lane_sql = ""
            args = [now]
            if lanes:
                lane_sql = " AND lane IN (" + ",".join("?" * len(lanes)) + ")"
                args += list(lanes)
            args.append(limit)
            # priority: deletions first, then episodes before claims, newest first (live work beats backfill).
            ordering = (" ORDER BY CASE action WHEN 'delete' THEN 0 ELSE 1 END, CASE lane WHEN 'episodes' THEN 0 ELSE 1 END, "
                        "json_extract(body_json, '$.timestamp') DESC, created_at DESC"
                        if order == "priority" else " ORDER BY CASE action WHEN 'delete' THEN 0 ELSE 1 END, available_at")
            rows = db.execute("SELECT * FROM deliveries WHERE state IN ('pending','retry') AND available_at<=?" + lane_sql +
                              ordering + " LIMIT ?", args).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                db.execute("UPDATE deliveries SET state='inflight', attempts=attempts+1, worker_id=?, lease_token=?, "
                           "lease_until=?, dispatch_started_at=NULL, updated_at=? WHERE delivery_id=?",
                           (worker_id, token, now + lease_seconds, now, row["delivery_id"]))
                d = dict(row)
                d.update(lease_token=token, attempts=row["attempts"] + 1, body=json.loads(row["body_json"]))
                out.append(d)
        return out

    def _leased(self, db, delivery_id, token):
        row = db.execute("SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
        if not row or row["state"] != "inflight" or row["lease_token"] != token:
            raise LeaseConflict("delivery is not held by this lease")
        return row

    def mark_dispatching(self, delivery_id, token):
        with self.tx() as db:
            row = self._leased(db, delivery_id, token)
            now = time.time()
            if row["lease_until"] <= now:
                raise LeaseConflict("lease expired before dispatch")
            db.execute("UPDATE deliveries SET dispatch_started_at=COALESCE(dispatch_started_at,?), updated_at=? WHERE delivery_id=?",
                       (now, now, delivery_id))

    def renew(self, delivery_id, token, lease_seconds=300.0):
        with self.tx() as db:
            self._leased(db, delivery_id, token)
            db.execute("UPDATE deliveries SET lease_until=?, updated_at=? WHERE delivery_id=?",
                       (time.time() + lease_seconds, time.time(), delivery_id))

    def ack(self, delivery_id, token, receipt):
        with self.tx() as db:
            self._leased(db, delivery_id, token)
            db.execute("UPDATE deliveries SET state='acked', receipt_json=?, updated_at=? WHERE delivery_id=?",
                       (jdump(receipt), time.time(), delivery_id))

    def fail(self, delivery_id, token, error, *, ambiguous=None, retryable=True, defer_only=False, charged_attempts=None, wait=None):
        """defer_only: the worker never dispatched and gives the item back (no attempt charged).
        charged_attempts: how many of the attempts count toward max_attempts and the backoff (default all of them);
        the attempt number itself still advances, so every attempt keeps its own job and operation identity."""
        now = time.time()
        with self.tx() as db:
            row = self._leased(db, delivery_id, token)
            if ambiguous is None:
                ambiguous = row["dispatch_started_at"] is not None
            if defer_only and not ambiguous:
                db.execute("UPDATE deliveries SET state=?, attempts=attempts-1, last_error=?, available_at=?, lease_token=NULL, "
                           "updated_at=? WHERE delivery_id=?",
                           ("pending" if row["attempts"] <= 1 else "retry", str(error)[:2000], now + 30, now, delivery_id))
                return "deferred"
            charged = row["attempts"] if charged_attempts is None else max(1, min(int(charged_attempts), row["attempts"]))
            if ambiguous:
                state = "quarantined"
            elif not retryable or charged >= self.max_attempts:
                state = "deadletter"
            else:
                state = "retry"
            # ``wait``: an attempt that says nothing about the document backs off by how many there have been, up to this.
            delay = (min(wait, self.backoff * (2 ** min(row["attempts"] - 1, 20))) if wait is not None
                     else min(self.max_backoff, self.backoff * (2 ** min(charged - 1, 20))))
            db.execute("UPDATE deliveries SET state=?, last_error=?, available_at=?, updated_at=? WHERE delivery_id=?",
                       (state, str(error)[:2000], now + delay, now, delivery_id))
            return state

    def reconcile(self, delivery_id, *, delivered, receipt=None, reason):
        if not reason or (delivered and not isinstance(receipt, dict)):
            raise ValueError("reconciliation needs a reason, and a receipt when delivered")
        with self.tx() as db:
            row = db.execute("SELECT state FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
            if not row or row[0] != "quarantined":
                raise LeaseConflict("only quarantined deliveries can be reconciled")
            db.execute("INSERT INTO reconciliations VALUES (?,?,?,?,?)",
                       (uuid.uuid4().hex, delivery_id, int(delivered), jdump({"reason": reason, "receipt": receipt}), time.time()))
            if delivered:
                db.execute("UPDATE deliveries SET state='acked', receipt_json=?, updated_at=? WHERE delivery_id=?",
                           (jdump(receipt), time.time(), delivery_id))
            else:
                db.execute("UPDATE deliveries SET state='retry', dispatch_started_at=NULL, lease_token=NULL, lease_until=NULL, "
                           "available_at=?, updated_at=? WHERE delivery_id=?", (time.time(), time.time(), delivery_id))

    CRASH_REQUEUE_REASON = "requeued_after_worker_crashes"
    REDRIVE_REASON = "operator_redrive"

    def requeue_after_crashes(self, delivery_id):
        """One more run for a delivery dead-lettered only because its worker kept dying before dispatch.

        Every lease of such a row expired with nothing sent (2026-10-21 02:32-03:21: deliver was OOM-killed six times
        holding one episode's lease, and the episode was never retained). It goes back to retry; its attempt count is
        kept, so the next run has a new attempt number (a new job identity) and a worker that still dies on it
        dead-letters it again at once. Once per delivery: the reconciliation row records it. A dispatched row (unknown
        outcome) is never requeued here."""
        now = time.time()
        with self.tx() as db:
            row = db.execute("SELECT state, last_error, dispatch_started_at FROM deliveries WHERE delivery_id=?",
                             (delivery_id,)).fetchone()
            if (not row or row["state"] != "deadletter" or row["last_error"] != "lease_expired_before_dispatch"
                    or row["dispatch_started_at"] is not None):
                raise LeaseConflict("only a never-dispatched lease-expiry dead letter can be requeued")
            if db.execute("SELECT 1 FROM reconciliations WHERE delivery_id=? AND json_extract(detail_json, '$.reason')=?",
                          (delivery_id, self.CRASH_REQUEUE_REASON)).fetchone():
                raise LeaseConflict("already requeued once after worker crashes")
            db.execute("INSERT INTO reconciliations VALUES (?,?,?,?,?)",
                       (uuid.uuid4().hex, delivery_id, 0, jdump({"reason": self.CRASH_REQUEUE_REASON, "receipt": {}}), now))
            db.execute("UPDATE deliveries SET state='retry', worker_id=NULL, lease_token=NULL, lease_until=NULL, "
                       "available_at=?, updated_at=? WHERE delivery_id=?", (now, now, delivery_id))

    def redrive(self, delivery_id, *, note):
        """One more run for a quarantined or dead-lettered retain, an operator's decision once the cause of its failures
        is fixed (Deliverer.redrive establishes that nothing can have been stored unseen). The attempt count is kept: the
        run gets a new attempt number, and a failure ends it as before. Recorded as a reconciliation."""
        now = time.time()
        with self.tx() as db:
            row = db.execute("SELECT state, action FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
            if not row or row["action"] != "retain" or row["state"] not in ("quarantined", "deadletter"):
                raise LeaseConflict("only a quarantined or dead-lettered retain can be redriven")
            db.execute("INSERT INTO reconciliations VALUES (?,?,?,?,?)",
                       (uuid.uuid4().hex, delivery_id, 0, jdump({"reason": self.REDRIVE_REASON, "receipt": {"note": note}}), now))
            db.execute("UPDATE deliveries SET state='retry', worker_id=NULL, lease_token=NULL, lease_until=NULL, "
                       "dispatch_started_at=NULL, available_at=?, updated_at=? WHERE delivery_id=?", (now, now, delivery_id))

    RELEASE_REASON = "unknown_outcome_released"
    RETIRE_REASON = "retired"

    def release_and_redrive(self, delivery_id, attempts, *, note):
        """One more run for a stuck retain whose attempts stored nothing (delivery_redrive): those attempts stop barring a
        retry (Deliverer._released_attempts), and the attempt count is kept, so this run has its own job identity."""
        now = time.time()
        with self.tx() as db:
            row = db.execute("SELECT state, action FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
            if not row or row["action"] != "retain" or row["state"] not in ("quarantined", "deadletter"):
                raise LeaseConflict("only a quarantined or dead-lettered retain can be redriven")
            db.execute("INSERT INTO reconciliations VALUES (?,?,?,?,?)",
                       (uuid.uuid4().hex, delivery_id, 0, jdump({"reason": self.RELEASE_REASON,
                                                                 "receipt": {"released_unknown_attempts": list(attempts), "note": note}}), now))
            db.execute("UPDATE deliveries SET state='retry', worker_id=NULL, lease_token=NULL, lease_until=NULL, "
                       "dispatch_started_at=NULL, available_at=?, updated_at=? WHERE delivery_id=?", (now, now, delivery_id))

    def retire_delivery(self, delivery_id, why):
        """A stuck retain nothing can come of: its episode is gone or has moved on. It leaves the outbox, on the record."""
        now = time.time()
        with self.tx() as db:
            row = db.execute("SELECT state, action FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
            if not row or row["action"] != "retain" or row["state"] not in ("quarantined", "deadletter"):
                raise LeaseConflict("only a quarantined or dead-lettered retain can be retired")
            db.execute("INSERT INTO reconciliations VALUES (?,?,?,?,?)",
                       (uuid.uuid4().hex, delivery_id, 0, jdump({"reason": self.RETIRE_REASON, "receipt": {"why": why, "was": row["state"]}}), now))
            db.execute("UPDATE deliveries SET state='superseded', updated_at=? WHERE delivery_id=?", (now, delivery_id))

    def delivery(self, delivery_id):
        row = self.q("SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,))
        return dict(row[0]) if row else None

    # ----------------------------------------------------------------- status
    def counts(self):
        def m(sql):
            return {r[0]: r[1] for r in self.q(sql)}
        return {
            "evidence_total": self.q("SELECT count(*) FROM evidence")[0][0],
            "evidence_by_class": m("SELECT evidence_class, count(*) FROM evidence GROUP BY 1"),
            "deliveries": m("SELECT lane||':'||state, count(*) FROM deliveries GROUP BY 1"),
            "gaps_open": m("SELECT code, count(*) FROM gaps WHERE state='open' GROUP BY 1"),
            "sessions": self.q("SELECT count(*) FROM sessions WHERE deleted_at IS NULL")[0][0],
            "sessions_deleted": self.q("SELECT count(*) FROM sessions WHERE deleted_at IS NOT NULL")[0][0],
            "episodes": m("SELECT status, count(*) FROM episodes GROUP BY 1"),
            "tombstones": self.q("SELECT count(*) FROM tombstones")[0][0],
            "lineage_edges": m("SELECT kind, count(*) FROM lineage GROUP BY 1"),
            'admission_states':m('SELECT state,count(*) FROM admission GROUP BY state'),
            'privacy_exclusions':self.q("SELECT count(*) FROM evidence WHERE json_extract(record_json,'$.privacy.excluded') IS NOT NULL")[0][0],
            'privacy_excluded_owner_mutations':self.q("SELECT coalesce(sum(json_extract(counts_json,'$.POLICY_EXCLUDED')),0) FROM admission WHERE reason='private_conversation_lineage'")[0][0],
        }


def _millis(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    from datetime import datetime
    return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
