"""Durable limits for one logical model job, including every queued continuation.

Counters are reservations, not best-effort post-hoc telemetry. Unknown delivery
keeps its full token charge and makes the job terminal. Nothing refunds or renews
limits on process/day/API restart. This ledger is separate from the global gate.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
import uuid
from urllib.parse import quote

TERMINAL = frozenset({'COMPLETED', 'BUDGET_EXHAUSTED', 'CANCELLED', 'AMBIGUOUS', 'FAILED'})


class JobStopped(RuntimeError):
    def __init__(self, job_id, status, reason):
        self.job_id, self.status, self.reason = job_id, status, reason
        super().__init__(f'{status}:{reason}')


def payload_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', value):
        raise ValueError('invalid_job_or_round_id')
    return value


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('invalid_request_hash')
    return value


def _positive(value, name, zero=False):
    if not isinstance(value, int) or isinstance(value, bool) or value < (0 if zero else 1):
        raise ValueError('invalid_' + name)
    return value


@dataclass(frozen=True)
class JobLimits:
    max_rounds: int
    max_calls: int
    max_prompt_tokens: int
    max_completion_tokens: int
    deadline: float

    def validate(self):
        for key in ('max_rounds', 'max_calls', 'max_prompt_tokens', 'max_completion_tokens'):
            _positive(getattr(self, key), key)
        if isinstance(self.deadline, bool) or not isinstance(self.deadline, (int, float)) or not math.isfinite(self.deadline) or self.deadline <= 0:
            raise ValueError('invalid_deadline')
        return self


class JobLedger:
    def __init__(self, path, *, allowed_root):
        # Caller must name an owned state root; no accidental default legacy DB.
        root, path = Path(allowed_root).absolute(), Path(path).absolute()
        if root.is_symlink() or root.resolve() != root or path.resolve() != path:
            raise ValueError('noncanonical_job_ledger_path')
        path.relative_to(root)
        if path == root or any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError('unsafe_job_ledger_path')
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        with closing(self._connect()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY, spec TEXT NOT NULL, bank_id TEXT NOT NULL,
                    kind TEXT NOT NULL, request_hash TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE', reason TEXT,
                    rounds INTEGER NOT NULL DEFAULT 0, calls INTEGER NOT NULL DEFAULT 0,
                    prompt_charged INTEGER NOT NULL DEFAULT 0,
                    completion_charged INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rounds (
                    round_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    round_key TEXT NOT NULL, payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL, owner TEXT, fence TEXT, lease_until REAL,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    UNIQUE(job_id,round_key)
                );
                CREATE TABLE IF NOT EXISTS calls (
                    reservation_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    round_id TEXT NOT NULL REFERENCES rounds(round_id),
                    request_hash TEXT NOT NULL, prompt_reserved INTEGER NOT NULL,
                    completion_reserved INTEGER NOT NULL, status TEXT NOT NULL,
                    actual_prompt INTEGER, actual_completion INTEGER,
                    created REAL NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                    event TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL
                );
            ''')
        path.chmod(0o600)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA foreign_keys=ON')
        return db

    @contextmanager
    def _tx(self):
        db = self._connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except JobStopped:
            # A terminal rejection is itself a durable state transition.
            db.commit()
            raise
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _event(self, db, job_id, event, detail):
        db.execute('INSERT INTO job_events(job_id,event,detail,at) VALUES(?,?,?,?)',
                   (job_id, event, json.dumps(detail, sort_keys=True), time.time()))

    def _row(self, db, job_id):
        row = db.execute('SELECT * FROM jobs WHERE job_id=?', (_id(job_id),)).fetchone()
        if row is None:
            raise ValueError('unknown_job')
        return row

    def _terminal(self, db, row, state, reason):
        if row['status'] not in TERMINAL:
            db.execute('UPDATE jobs SET status=?,reason=?,updated=? WHERE job_id=?', (state, reason, time.time(), row['job_id']))
            db.execute("UPDATE rounds SET status=?,updated=? WHERE job_id=? AND status IN ('SCHEDULED','RUNNING')", (state, time.time(), row['job_id']))
            self._event(db, row['job_id'], state, {'reason': reason})
        else:
            state, reason = row['status'], row['reason']
        raise JobStopped(row['job_id'], state, reason)

    def _active(self, db, job_id):
        row = self._row(db, job_id)
        if row['status'] in TERMINAL:
            raise JobStopped(job_id, row['status'], row['reason'])
        if time.time() >= json.loads(row['spec'])['limits']['deadline']:
            self._terminal(db, row, 'BUDGET_EXHAUSTED', 'deadline')
        return row

    def create(self, job_id, bank_id, kind, limits, request_hash, *, scope_hash=None,remote_selection=None,attempt=None):
        _id(job_id); _id(bank_id); _id(kind); _hash(request_hash)
        if scope_hash is not None: _hash(scope_hash)
        if isinstance(limits, dict): limits = JobLimits(**limits)
        limits.validate()
        fields={'bank_id': bank_id, 'kind': kind, 'request_hash': request_hash,
                'scope_hash': scope_hash, 'limits': asdict(limits)}
        if remote_selection is not None:
            if not isinstance(remote_selection,dict) or len(json.dumps(remote_selection).encode())>65536:
                raise ValueError('remote_selection_bound_required')
            fields['remote_selection']=remote_selection
        # Which attempt of its delivery this is, past the first (a first attempt's spec is what it always was).
        if attempt is not None and attempt>1:fields['attempt']=int(attempt)
        spec = json.dumps(fields, sort_keys=True, separators=(',', ':'))
        with self._tx() as db:
            old = db.execute('SELECT spec FROM jobs WHERE job_id=?', (job_id,)).fetchone()
            if old:
                if old['spec'] != spec: raise ValueError('immutable_job_spec_collision')
            else:
                now = time.time()
                db.execute('INSERT INTO jobs(job_id,spec,bank_id,kind,request_hash,created,updated) VALUES(?,?,?,?,?,?,?)',
                           (job_id, spec, bank_id, kind, request_hash, now, now))
                self._event(db, job_id, 'CREATED', {'limits': asdict(limits)})
        return self.get(job_id)

    def get(self, job_id):
        with closing(self._connect()) as db:
            row = dict(self._row(db, job_id)); row['spec'] = json.loads(row['spec'])
            row['round_records'] = [dict(r) for r in db.execute('SELECT * FROM rounds WHERE job_id=? ORDER BY created,round_id', (job_id,))]
            row['call_records'] = [dict(r) for r in db.execute('SELECT * FROM calls WHERE job_id=? ORDER BY created,reservation_id', (job_id,))]
            return row

    def summary(self):
        """Read-only aggregate metrics: no request bodies, hashes, or source IDs."""
        with closing(sqlite3.connect('file:' + quote(str(self.path)) + '?mode=ro', uri=True, timeout=10)) as db:
            db.execute('BEGIN')
            states = dict(db.execute('SELECT status,count(*) FROM jobs GROUP BY status'))
            rounds, calls, prompt, completion = db.execute('SELECT coalesce(sum(rounds),0),coalesce(sum(calls),0),coalesce(sum(prompt_charged),0),coalesce(sum(completion_charged),0) FROM jobs').fetchone()
            call_states = dict(db.execute('SELECT status,count(*) FROM calls GROUP BY status'))
            return {'states': states, 'jobs': sum(states.values()), 'rounds': rounds, 'calls': calls,
                    'charged_prompt_tokens': prompt, 'charged_completion_tokens': completion,
                    'unknown_calls': call_states.get('UNKNOWN', 0),
                    'inflight_calls': call_states.get('RESERVED', 0) + call_states.get('DISPATCHED', 0),
                    'cancelled_jobs': states.get('CANCELLED', 0)}

    def checkpoint(self, job_id, *, bank_id=None, kind=None, request_hash=None):
        with self._tx() as db:
            row = self._active(db, job_id)
            if any(value is not None and row[key] != value for key, value in
                   (('bank_id', bank_id), ('kind', kind), ('request_hash', request_hash))):
                raise ValueError('job_identity_mismatch')
            return dict(row)

    def reconcile_expired(self, *, kinds=None):
        """Fence abandoned rounds without replay, including across API restarts.

        This uses durable lease expiry, not PID guesses. Unsettled reservations
        remain fully charged and become UNKNOWN. A scheduled, unstarted round
        survives until its job deadline and can safely be claimed after restart.
        """
        if kinds is not None:
            kinds = tuple(_id(k) for k in kinds)
        changed = []
        with self._tx() as db:
            rows = db.execute("SELECT * FROM jobs WHERE status='ACTIVE'").fetchall()
            now = time.time()
            for row in rows:
                if kinds is not None and row['kind'] not in kinds: continue
                expired = db.execute("SELECT 1 FROM rounds WHERE job_id=? AND status='RUNNING' AND lease_until<=?", (row['job_id'], now)).fetchone()
                deadline = now >= json.loads(row['spec'])['limits']['deadline']
                if not expired and not deadline: continue
                db.execute("UPDATE calls SET status='UNKNOWN',updated=? WHERE job_id=? AND status IN ('RESERVED','DISPATCHED')", (now, row['job_id']))
                state, reason = ('BUDGET_EXHAUSTED', 'deadline') if deadline else ('AMBIGUOUS', 'expired_round_requires_reconciliation')
                try: self._terminal(db, row, state, reason)
                except JobStopped as exc: changed.append({'job_id': row['job_id'], 'status': exc.status, 'reason': exc.reason})
        return changed

    def reserve_round(self, job_id, round_key, request_hash):
        _id(round_key); _hash(request_hash)
        with self._tx() as db:
            row = self._active(db, job_id)
            old = db.execute('SELECT * FROM rounds WHERE job_id=? AND round_key=?', (job_id, round_key)).fetchone()
            if old:
                if old['payload_hash'] != request_hash: raise ValueError('round_payload_collision')
                return dict(old)
            lim = json.loads(row['spec'])['limits']
            for used, cap, reason in (('rounds','max_rounds','max_rounds'),('calls','max_calls','max_calls'),
                                      ('prompt_charged','max_prompt_tokens','prompt_tokens'),('completion_charged','max_completion_tokens','completion_tokens')):
                if row[used] >= lim[cap]: self._terminal(db, row, 'BUDGET_EXHAUSTED', reason)
            rid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'engmem-job-round:' + job_id + ':' + round_key))
            now = time.time()
            db.execute("INSERT INTO rounds(round_id,job_id,round_key,payload_hash,status,created,updated) VALUES(?,?,?,?,'SCHEDULED',?,?)",
                       (rid, job_id, round_key, request_hash, now, now))
            db.execute('UPDATE jobs SET rounds=rounds+1,updated=? WHERE job_id=?', (now, job_id))
            self._event(db, job_id, 'ROUND_RESERVED', {'round_id': rid, 'round_key': round_key})
            return dict(db.execute('SELECT * FROM rounds WHERE round_id=?', (rid,)).fetchone())

    def start_round(self, job_id, round_id, owner, *, lease_seconds=120):
        _id(owner)
        if not isinstance(lease_seconds, (int, float)) or isinstance(lease_seconds, bool) or not 0 < lease_seconds <= 600:
            raise ValueError('invalid_lease')
        with self._tx() as db:
            row = self._active(db, job_id)
            r = db.execute('SELECT * FROM rounds WHERE round_id=? AND job_id=?', (round_id, job_id)).fetchone()
            if not r: raise ValueError('unknown_round')
            if r['status'] == 'COMPLETED': return None
            if r['status'] == 'RUNNING':
                if r['lease_until'] > time.time(): raise ValueError('round_busy')
                uncertain = db.execute("SELECT 1 FROM calls WHERE round_id=? AND status IN ('RESERVED','DISPATCHED','UNKNOWN')", (round_id,)).fetchone()
                if uncertain: self._terminal(db, row, 'AMBIGUOUS', 'interrupted_model_dispatch')
                # Even with settled calls, a crash may precede fact/observation
                # commit. Replay cannot claim completion; require reconciliation.
                self._terminal(db, row, 'AMBIGUOUS', 'interrupted_round_requires_reconciliation')
            if r['status'] != 'SCHEDULED': raise ValueError('round_not_schedulable')
            fence = uuid.uuid4().hex
            db.execute("UPDATE rounds SET status='RUNNING',owner=?,fence=?,lease_until=?,updated=? WHERE round_id=?",
                       (owner, fence, time.time()+lease_seconds, time.time(), round_id))
            return fence

    def _running(self, db, job_id, round_id, fence=None):
        row = self._active(db, job_id)
        r = db.execute('SELECT * FROM rounds WHERE round_id=? AND job_id=?', (round_id, job_id)).fetchone()
        if not r or r['status'] != 'RUNNING': raise ValueError('round_not_running')
        if fence is not None and r['fence'] != fence: raise ValueError('round_fence_mismatch')
        if r['lease_until'] <= time.time(): self._terminal(db, row, 'AMBIGUOUS', 'round_lease_expired')
        return row, r

    def heartbeat(self, job_id, round_id, fence, *, lease_seconds=120):
        if not 0 < lease_seconds <= 600: raise ValueError('invalid_lease')
        with self._tx() as db:
            self._running(db, job_id, round_id, fence)
            db.execute('UPDATE rounds SET lease_until=?,updated=? WHERE round_id=?', (time.time()+lease_seconds,time.time(),round_id))

    def reserve_call(self, job_id, round_id, request_hash, prompt_tokens, completion_cap, *, fence=None):
        _hash(request_hash); _positive(prompt_tokens, 'prompt_tokens'); _positive(completion_cap, 'completion_cap')
        with self._tx() as db:
            row, _ = self._running(db, job_id, round_id, fence)
            # An unsettled earlier call may still be executing remotely. No new
            # calls (including concurrent branches) borrow that reservation.
            if db.execute("SELECT 1 FROM calls WHERE job_id=? AND status IN ('RESERVED','DISPATCHED','UNKNOWN')", (job_id,)).fetchone():
                raise ValueError('job_call_inflight')
            lim = json.loads(row['spec'])['limits']
            for value, maximum, reason in ((row['calls']+1,lim['max_calls'],'max_calls'),
                    (row['prompt_charged']+prompt_tokens,lim['max_prompt_tokens'],'prompt_tokens'),
                    (row['completion_charged']+completion_cap,lim['max_completion_tokens'],'completion_tokens')):
                if value > maximum: self._terminal(db, row, 'BUDGET_EXHAUSTED', reason)
            ident, now = uuid.uuid4().hex, time.time()
            db.execute("INSERT INTO calls(reservation_id,job_id,round_id,request_hash,prompt_reserved,completion_reserved,status,created,updated) VALUES(?,?,?,?,?,?,'RESERVED',?,?)",
                       (ident,job_id,round_id,request_hash,prompt_tokens,completion_cap,now,now))
            db.execute('UPDATE jobs SET calls=calls+1,prompt_charged=prompt_charged+?,completion_charged=completion_charged+?,updated=? WHERE job_id=?', (prompt_tokens,completion_cap,now,job_id))
            self._event(db,job_id,'CALL_RESERVED',{'reservation_id':ident,'round_id':round_id,'prompt_tokens':prompt_tokens,'completion_cap':completion_cap})
            return {'reservation_id':ident,'job_id':job_id,'round_id':round_id,'request_hash':request_hash,'prompt_tokens':prompt_tokens,'completion_cap':completion_cap,'deadline':lim['deadline']}

    def authorize_dispatch(self, job_id, reservation_id, request_hash, *, prompt_tokens=None, completion_cap=None):
        with self._tx() as db:
            row=self._active(db,job_id)
            c=db.execute('SELECT * FROM calls WHERE reservation_id=? AND job_id=?',(reservation_id,job_id)).fetchone()
            if not c or c['request_hash']!=request_hash: raise ValueError('reservation_identity_mismatch')
            if ((prompt_tokens is not None and c['prompt_reserved']!=prompt_tokens) or
                    (completion_cap is not None and c['completion_reserved']!=completion_cap)):
                raise ValueError('reservation_token_mismatch')
            self._running(db,job_id,c['round_id'])
            if c['status']!='RESERVED': raise ValueError('reservation_already_dispatched')
            db.execute("UPDATE calls SET status='DISPATCHED',updated=? WHERE reservation_id=?",(time.time(),reservation_id))
            self._event(db,job_id,'CALL_DISPATCHED',{'reservation_id':reservation_id})
            return json.loads(row['spec'])['limits']['deadline']

    def settle(self, job_id, reservation_id, prompt_tokens, completion_tokens, *, prompt_exact=True, provider_rejected=None,
               overrun=False):
        # prompt_exact=False: a hosted provider's chat template is not reproduced locally, so its
        # prompt count only has to fit the conservative reservation, which stays charged in full.
        # provider_rejected: the HTTP status with which the backend as a whole (quota, rate limit, credentials, model)
        # refused this call before generating anything; it is settled at zero usage and recorded as such.
        # overrun: the backend reported more output than the call reserved and cannot enforce the cap (the gate decides
        # this for routed models only); the call is settled at its reported usage, the excess recorded, never AMBIGUOUS.
        if provider_rejected is not None and (prompt_tokens, completion_tokens) != (0, 0):
            raise ValueError('provider_rejection_has_usage')
        _positive(prompt_tokens,'actual_prompt',zero=True);_positive(completion_tokens,'actual_completion',zero=True)
        with self._tx() as db:
            row=self._row(db,job_id)
            c=db.execute('SELECT * FROM calls WHERE reservation_id=? AND job_id=?',(reservation_id,job_id)).fetchone()
            if not c: raise ValueError('unknown_reservation')
            if c['status']=='SETTLED':
                if (c['actual_prompt'],c['actual_completion'])!=(prompt_tokens,completion_tokens): raise ValueError('usage_receipt_collision')
                return
            if c['status']!='DISPATCHED': raise ValueError('reservation_not_dispatched')
            if (prompt_tokens!=c['prompt_reserved'] if prompt_exact else prompt_tokens>c['prompt_reserved']) or (completion_tokens>c['completion_reserved'] and not overrun):
                db.execute("UPDATE calls SET status='UNKNOWN',updated=? WHERE reservation_id=?",(time.time(),reservation_id))
                self._terminal(db,row,'AMBIGUOUS','unverified_usage')
            now=time.time()
            db.execute("UPDATE calls SET status='SETTLED',actual_prompt=?,actual_completion=?,updated=? WHERE reservation_id=?",(prompt_tokens,completion_tokens,now,reservation_id))
            db.execute('UPDATE jobs SET completion_charged=completion_charged-?+?,updated=? WHERE job_id=?',(c['completion_reserved'],completion_tokens,now,job_id))
            detail={'reservation_id':reservation_id,'prompt_tokens':prompt_tokens,'completion_tokens':completion_tokens}
            if provider_rejected is not None:detail['provider_rejected']=int(provider_rejected)
            if completion_tokens>c['completion_reserved']:detail['output_overrun']=completion_tokens-c['completion_reserved']
            self._event(db,job_id,'CALL_SETTLED',detail)

    def rejected_without_generation(self, job_id):
        """True only for a FAILED job whose every call the backend refused outright (settled at zero usage with a
        recorded provider rejection): nothing was generated, so a retry of its work spends nothing twice."""
        with closing(self._connect()) as db:
            row=db.execute('SELECT status FROM jobs WHERE job_id=?',(job_id,)).fetchone()
            if not row or row[0]!='FAILED':return False
            calls=db.execute('SELECT reservation_id,status,actual_prompt,actual_completion FROM calls WHERE job_id=?',(job_id,)).fetchall()
            if not calls or any(c[1]!='SETTLED' or (c[2],c[3])!=(0,0) for c in calls):return False
            rejected=set()
            for (detail,) in db.execute("SELECT detail FROM job_events WHERE job_id=? AND event='CALL_SETTLED'",(job_id,)):
                d=json.loads(detail)
                if d.get('provider_rejected') is not None:rejected.add(d.get('reservation_id'))
            return all(c[0] in rejected for c in calls)

    def failed_before_any_call(self, job_id):
        """True only for a FAILED job that never reserved a call. Every model call needs a reservation first (the gate
        grants it, Hindsight's only qualified transport asks for it), so nothing was sent to a model: e.g. a reserve
        that outlived Hindsight's 20 s limit while a restarted gate rebuilt a long session's fold (2026-10-22)."""
        with closing(self._connect()) as db:
            row=db.execute('SELECT status FROM jobs WHERE job_id=?',(job_id,)).fetchone()
            if not row or row[0]!='FAILED':return False
            return db.execute('SELECT count(*) FROM calls WHERE job_id=?',(job_id,)).fetchone()[0]==0

    def hit_output_cap(self, job_id):
        """True only for a FAILED job one of whose settled calls generated its whole reserved completion: the answer
        was cut at the output cap (Hindsight: OutputTooLongError). 2026-10-22: a dense 24 000-character episode needed
        more than the 3 200 tokens the local model may write per extraction; a backend that does not cut there can
        take the retry instead of the same cut repeating until the retain dead-letters."""
        with closing(self._connect()) as db:
            row=db.execute('SELECT status FROM jobs WHERE job_id=?',(job_id,)).fetchone()
            if not row or row[0]!='FAILED':return False
            return db.execute("SELECT count(*) FROM calls WHERE job_id=? AND status='SETTLED' AND completion_reserved>0 "
                              "AND actual_completion>=completion_reserved",(job_id,)).fetchone()[0]>0

    def unknown(self, job_id, reservation_id, reason='remote_outcome_unknown'):
        with self._tx() as db:
            row=self._row(db,job_id)
            c=db.execute('SELECT * FROM calls WHERE reservation_id=? AND job_id=?',(reservation_id,job_id)).fetchone()
            if not c: raise ValueError('unknown_reservation')
            if c['status']=='SETTLED': return
            db.execute("UPDATE calls SET status='UNKNOWN',updated=? WHERE reservation_id=?",(time.time(),reservation_id))
            self._terminal(db,row,'AMBIGUOUS',reason)

    def finish_round(self, job_id, round_id, fence):
        with self._tx() as db:
            self._running(db,job_id,round_id,fence)
            if db.execute("SELECT 1 FROM calls WHERE round_id=? AND status!='SETTLED'",(round_id,)).fetchone():
                self._terminal(db,self._row(db,job_id),'AMBIGUOUS','unfinished_dispatch')
            db.execute("UPDATE rounds SET status='COMPLETED',updated=? WHERE round_id=?",(time.time(),round_id))
            self._event(db,job_id,'ROUND_COMPLETED',{'round_id':round_id})

    def complete(self, job_id):
        with self._tx() as db:
            row=self._active(db,job_id)
            if db.execute("SELECT 1 FROM rounds WHERE job_id=? AND status!='COMPLETED'",(job_id,)).fetchone():
                raise ValueError('job_has_unfinished_rounds')
            if row['rounds']==0: raise ValueError('job_has_no_rounds')
            db.execute("UPDATE jobs SET status='COMPLETED',updated=? WHERE job_id=?",(time.time(),job_id))
            self._event(db,job_id,'COMPLETED',{})

    def cancel(self, job_id, reason='caller_cancelled'):
        try:
            with self._tx() as db:self._terminal(db,self._row(db,job_id),'CANCELLED',reason)
        except JobStopped:return self.get(job_id)

    def fail(self, job_id, reason='operation_failed'):
        try:
            with self._tx() as db:self._terminal(db,self._row(db,job_id),'FAILED',reason)
        except JobStopped:return self.get(job_id)
