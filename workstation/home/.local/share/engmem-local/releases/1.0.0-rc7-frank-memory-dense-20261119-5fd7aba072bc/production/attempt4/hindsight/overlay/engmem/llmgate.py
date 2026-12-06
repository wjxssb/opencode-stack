"""Bounded shared-model admission with durable conservative token reservations.

A fresh idle/identity sample precedes dispatch. There remains a check/admit race
with independent user traffic; one finite memory call can overlap that traffic.
Unknown delivery outcomes retain their full reservation, including across UTC
midnight and process restart, until an explicit authoritative reconciliation.
"""
from __future__ import annotations
from contextlib import contextmanager
import datetime as dt
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import re
import time
import urllib.error
import urllib.request
import uuid
from .native_tokens import NativeCounter

log = logging.getLogger('engmem.llmgate')
MAX_INPUT_BYTES = 256_000
MAX_RESPONSE_BYTES = 4_000_000


def _read_limited(reader, limit, deadline, connection=None, exact=None):
    """Bound bytes AND wall time; read1 prevents a slow trickle extending read()."""
    data = bytearray()
    target = exact if exact is not None else limit + 1
    while len(data) < target:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('body_deadline')
        sock = connection or getattr(getattr(getattr(reader, 'fp', None), 'raw', None), '_sock', None)
        if sock is not None:
            sock.settimeout(remaining)
        block = getattr(reader, 'read1', reader.read)(min(65_536, target - len(data)))
        if time.monotonic() > deadline:
            raise TimeoutError('body_deadline')
        if not block:
            break
        data.extend(block)
    if len(data) > limit:
        raise ValueError('body_limit')
    if exact is not None and len(data) != exact:
        raise ValueError('incomplete_request')
    return bytes(data)


def _get(url, timeout=3):
    deadline = time.monotonic() + timeout
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(_read_limited(response, 1_000_000, deadline))


class SharedModelMonitor:
    def __init__(self, gcfg):
        self.g = gcfg
        self.lock = threading.Lock()
        self.sample_lock = threading.Lock()
        self.ours_inflight = False
        self.last_foreign_busy = time.time()
        self.last_sample = None
        self.identity = None
        self.identity_changes = 0
        self.collisions = 0
        self.collided = False

    def sample(self, verify_model=False):
        # Serialize samples so an earlier network response cannot overwrite a
        # newer admission observation. Each read has a finite network timeout.
        with self.sample_lock:
            try:
                metrics = _get(self.g['backend'] + '/metrics')
                gw = _get(self.g['gateway_status'])
                live = metrics.get('live') or {}
                pid = gw.get('pid')
                ident = None
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                    try:
                        ident = (pid, Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19])
                    except (OSError, IndexError):
                        ident = (pid, None)
                ready = (gw.get('state') == 'ready' and gw.get('active_model') == self.g['gateway_model']
                         and ident is not None and ident[1] is not None)
                expected = self.g.get('expected_identity')
                if expected:
                    ready = ready and ident == (expected['pid'], str(expected['start_ticks']))
                if verify_model:
                    models = _get(self.g['backend'] + '/v1/models')
                    ready = ready and any(isinstance(m, dict) and m.get('id') == self.g['model'] for m in models.get('data', []))
                gateway_busy = (gw.get('active_requests') or 0) > 0 or (gw.get('queued_requests') or 0) > 0
                queued = (live.get('queued') or 0) > 0
                busy = live.get('state') != 'idle' or queued or gateway_busy
                now = time.time()
                with self.lock:
                    if self.ours_inflight and gateway_busy and not self.collided:
                        self.collisions += 1
                        self.collided = True
                    if self.identity and ident != self.identity:
                        self.identity_changes += 1
                        self.last_foreign_busy = now
                    self.identity = ident
                    # Gateway traffic is foreign even while our direct backend
                    # request is in flight: every observation resets quiet time.
                    if not ready or gateway_busy or queued or (busy and not self.ours_inflight):
                        self.last_foreign_busy = now
                    self.last_sample = {'at': now, 'ready': ready, 'busy': busy,
                                        'state': live.get('state'), 'queued': live.get('queued'),
                                        'gw_active': gw.get('active_requests'), 'gw_queued': gw.get('queued_requests'),
                                        'pid': pid, 'model_verified': verify_model}
            except Exception as exc:
                with self.lock:
                    self.last_foreign_busy = time.time()
                    self.last_sample = {'at': time.time(), 'ready': False, 'error': type(exc).__name__}

    def quiet_for(self):
        with self.lock:
            sample = self.last_sample or {}
            if not sample.get('ready') or time.time() - sample.get('at', 0) > 10:
                return 0.0
            return max(0.0, time.time() - self.last_foreign_busy)

    def admit(self, quiet_seconds):
        self.sample(verify_model=True)
        with self.lock:
            sample = self.last_sample or {}
            if (self.ours_inflight or not sample.get('ready') or sample.get('busy')
                    or not sample.get('model_verified') or time.time() - sample.get('at', 0) > 3
                    or time.time() - self.last_foreign_busy < quiet_seconds):
                return False
            self.ours_inflight = True
            self.collided = False
            return True

    def finish(self):
        with self.lock:
            self.ours_inflight = False

    def run(self, stop):
        while not stop.is_set():
            self.sample()
            stop.wait(2.0)


class Ledger:
    """SQLite is authoritative; JSONL is a metadata-only audit projection.

    Active/unknown reservations from older days remain deducted from today's
    budget. Completed usage belongs to admission day. No automatic refund of
    ambiguous remote outcomes and no midnight reset of unfinished requests.
    """
    def __init__(self, path, budget, max_requests=None):
        self.path = Path(path)
        self.budget = int(budget)
        if self.budget <= 0:
            raise ValueError('invalid_budget')
        self.max_requests = max_requests
        if max_requests is not None and (not isinstance(max_requests, int) or isinstance(max_requests, bool) or max_requests <= 0):
            raise ValueError('invalid_request_budget')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = self.path.with_suffix('.sqlite3')
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS reservation(
                  id TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL,
                  state TEXT NOT NULL, charged INTEGER NOT NULL, event TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS legacy(day TEXT PRIMARY KEY, tokens INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            ''')
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM metadata WHERE key='legacy_imported'").fetchone():
                legacy = self.path.with_suffix('.state.json')
                if legacy.exists():
                    old = json.loads(legacy.read_text())
                    day, tokens = old.get('day'), old.get('tokens')
                    if not isinstance(day, str) or not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
                        raise ValueError('invalid_legacy_budget_state')
                    db.execute('INSERT OR IGNORE INTO legacy VALUES(?,?)', (day, tokens))
                db.execute("INSERT INTO metadata VALUES('legacy_imported','1')")
            db.commit()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        try:
            db.execute('PRAGMA synchronous=FULL')
            yield db
        finally:
            db.close()

    def _today(self):
        return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d')

    def _remaining(self, db):
        day = self._today()
        spent = db.execute('SELECT coalesce(sum(tokens),0) FROM legacy WHERE day=?', (day,)).fetchone()[0]
        spent += db.execute("SELECT coalesce(sum(charged),0) FROM reservation WHERE day=? OR state IN ('reserved','unknown')", (day,)).fetchone()[0]
        return self.budget - spent

    def remaining(self):
        with self._connect() as db:
            return self._remaining(db)

    def requests_remaining(self):
        with self._connect() as db:
            count = db.execute('SELECT count(*) FROM reservation').fetchone()[0]
        return None if self.max_requests is None else max(0, self.max_requests - count)

    def reserve(self, tokens):
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
            raise ValueError('invalid_reservation')
        ident = uuid.uuid4().hex
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            count = db.execute('SELECT count(*) FROM reservation').fetchone()[0]
            if self._remaining(db) < tokens or (self.max_requests is not None and count >= self.max_requests):
                db.rollback()
                return None
            db.execute('INSERT INTO reservation VALUES(?,?,?,?,?,?)',
                       (ident, self._today(), tokens, 'reserved', tokens, '{}'))
            db.commit()
        return ident

    def settle(self, ident, event, verified_tokens=None):
        safe = dict(event)
        safe['observed_utc'] = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT reserved,state,event FROM reservation WHERE id=?', (ident,)).fetchone()
            if row is None:
                raise ValueError('reservation_missing')
            # Settlement is idempotent. Unknown requires explicit reconciliation,
            # never a retry that could spend another request against the same id.
            if row[1] != 'reserved':
                db.rollback()
                return
            if verified_tokens is None:
                state, charged = 'unknown', max(row[0], safe.get('observed_total_tokens', 0))
            elif not isinstance(verified_tokens, int) or isinstance(verified_tokens, bool) or verified_tokens < 0:
                raise ValueError('invalid_verified_usage')
            else:
                state, charged = 'completed', verified_tokens
            safe.update(reservation_id=ident, reserved_tokens=row[0], charged_tokens=charged, budget_state=state)
            db.execute('UPDATE reservation SET state=?,charged=?,event=? WHERE id=?',
                       (state, charged, json.dumps(safe, ensure_ascii=False), ident))
            db.commit()
        self.record(safe)

    def record(self, event):
        # This projection never changes budget accounting and never includes
        # prompt/output payloads. Failure cannot erase the committed reservation.
        try:
            with self.path.open('a') as out:
                out.write(json.dumps(event, ensure_ascii=False) + '\n')
        except OSError:
            log.error('llm_gate_audit_projection_unavailable')


def prepare_payload(value, gcfg):
    if not isinstance(value, dict):
        raise ValueError('invalid_request')
    messages = value.get('messages')
    if not isinstance(messages, list) or not 0 < len(messages) <= 256:
        raise ValueError('invalid_messages')
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in ('system', 'user', 'assistant', 'tool', 'developer'):
            raise ValueError('invalid_message')
        content = message.get('content')
        if content is not None and not isinstance(content, str):
            if not isinstance(content, list) or any(not isinstance(part, dict) or set(part) != {'type', 'text'}
                                                  or part.get('type') != 'text' or not isinstance(part.get('text'), str) for part in content):
                raise ValueError('text_only_request')
        if set(message) - {'role', 'content', 'name', 'tool_call_id', 'tool_calls'}:
            raise ValueError('unsupported_message_fields')
    requested = value.get('max_tokens', value.get('max_completion_tokens', gcfg['max_tokens']))
    if not isinstance(requested, int) or isinstance(requested, bool) or requested <= 0:
        raise ValueError('invalid_output_limit')
    cap = min(requested, int(gcfg['max_tokens']))
    if not 0 < cap <= 8192:
        raise ValueError('invalid_output_limit')
    if value.get('n', 1) != 1 or value.get('best_of', 1) != 1:
        raise ValueError('single_completion_required')
    payload = {k: value[k] for k in ('messages', 'tools', 'tool_choice', 'response_format', 'stop') if k in value}
    payload.update(model=gcfg['model'], stream=False, temperature=0, max_tokens=cap,
                   chat_template_kwargs={'enable_thinking': False})
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('input_limit')
    prompt_tokens = NativeCounter(gcfg.get('tokenizer')).count(payload)
    if prompt_tokens > int(gcfg.get('max_prompt_tokens', 12000)):
        raise ValueError('prompt_token_limit')
    return raw, cap, prompt_tokens + cap


def verified_usage(decoded, cap, reservation, expected_prompt_tokens=None):
    if not isinstance(decoded, dict) or not isinstance(decoded.get('choices'), list) or len(decoded['choices']) != 1:
        raise ValueError('invalid_backend_response')
    usage = decoded.get('usage')
    if not isinstance(usage, dict):
        raise ValueError('missing_usage')
    values = [usage.get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')]
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in values):
        raise ValueError('invalid_usage')
    if values[0] + values[1] != values[2] or values[1] > cap or values[2] > reservation:
        raise ValueError('usage_bound_violation')
    if expected_prompt_tokens is not None and values[0] != expected_prompt_tokens:
        raise ValueError('production_tokenizer_count_mismatch')
    return values[2]


def make_handler(gcfg, key, monitor, ledger, stats, job_ledger=None):
    from .job_budget import JobStopped, payload_hash
    single = threading.Lock()

    class H(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_): pass

        def reply(self, code, body):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def auth(self):
            return hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + key)

        def do_GET(self):
            if not self.auth(): return self.reply(401, {'error': 'auth_required'})
            if self.path == '/v1/models':
                return self.reply(200, {'object': 'list', 'data': [{'id': gcfg['model'], 'object': 'model'}]})
            if self.path == '/internal/status':
                job_status=job_ledger.summary() if job_ledger is not None else {'mode':'component_jobless'}
                return self.reply(200, {'quiet_seconds': round(monitor.quiet_for(), 1), 'required_quiet': gcfg['quiet_seconds'],
                                        'budget_remaining': ledger.remaining(), 'requests_remaining': ledger.requests_remaining(), 'sample': monitor.last_sample,
                                        'identity_changes': monitor.identity_changes, 'user_collisions': monitor.collisions,
                                        'job_budgets':job_status, **stats})
            return self.reply(404, {'error': 'route_not_allowed'})

        def do_POST(self):
            if not self.auth(): return self.reply(401, {'error': 'auth_required'})
            if self.path not in ('/v1/chat/completions','/internal/job/reserve'):
                return self.reply(404, {'error': 'route_not_allowed'})
            reserving=self.path=='/internal/job/reserve'
            if (reserving or gcfg.get('require_jobs')) and job_ledger is None:
                return self.reply(503, {'error':'job_ledger_unavailable'})
            job_id=self.headers.get('X-Engmem-Job-ID')
            grant_id=self.headers.get('X-Engmem-Reservation-ID')
            if not reserving and job_ledger is not None and (not job_id or not grant_id):
                return self.reply(403, {'error':'durable_job_reservation_required'})
            try:
                if self.headers.get('Transfer-Encoding'): raise ValueError('transfer_encoding_not_allowed')
                n = int(self.headers.get('Content-Length', '0'))
                if not 0 < n <= MAX_INPUT_BYTES: raise ValueError('input_limit')
                if getattr(self, 'connection', None) is not None:
                    self.connection.settimeout(5)
                incoming = _read_limited(self.rfile, MAX_INPUT_BYTES, time.monotonic() + 5,
                                         connection=getattr(self, 'connection', None), exact=n)
                value=json.loads(incoming)
                if reserving and not isinstance(value,dict):raise ValueError('job_object_required')
                raw, cap, reserved_tokens = prepare_payload(value.get('payload') if reserving else value, gcfg)
            except (ValueError, TypeError, TimeoutError, OSError, RecursionError, subprocess.TimeoutExpired):
                self.close_connection = True
                return self.reply(400, {'error': 'invalid_or_oversize_request'})
            if reserving:
                try:
                    if set(value)-{'job_id','round_id','fence','payload'}:
                        raise ValueError('unsupported_job_reserve_fields')
                    if not isinstance(value.get('fence'),str) or not re.fullmatch('[a-f0-9]{32}',value['fence']):
                        raise ValueError('durable_round_fence_required')
                    grant=job_ledger.reserve_call(value['job_id'],value['round_id'],payload_hash(json.loads(raw)),
                        reserved_tokens-cap,cap,fence=value.get('fence'))
                    return self.reply(200,{**grant,'payload':json.loads(raw)})
                except JobStopped as exc:
                    return self.reply(429,{'error':exc.reason,'job_status':exc.status})
                except (ValueError,KeyError,TypeError):
                    return self.reply(409,{'error':'job_reservation_rejected'})
            started = time.monotonic()
            deadline = started + float(gcfg['hold_seconds'])
            job_deadline=None
            if job_ledger is not None:
                try:
                    job_deadline=json.loads(job_ledger.checkpoint(job_id)['spec'])['limits']['deadline']
                    deadline=min(deadline,started+max(0,job_deadline-time.time()))
                except JobStopped as exc:
                    return self.reply(429,{'error':exc.reason,'job_status':exc.status})
                except (ValueError,KeyError,TypeError):
                    return self.reply(403,{'error':'job_identity_rejected'})
            if not single.acquire(timeout=max(0, deadline - time.monotonic())):
                stats['rejected_concurrency'] += 1
                return self.reply(503, {'error': 'single_flight'})
            ident = None
            admitted = False
            job_dispatched=False
            event = {'status': 'rejected'}
            try:
                while True:
                    if job_ledger is not None:job_ledger.checkpoint(job_id)
                    if ledger.remaining() < reserved_tokens or ledger.requests_remaining() == 0:
                        stats['rejected_budget'] += 1
                        return self.reply(429, {'error': 'daily_memory_token_budget_exhausted'})
                    if monitor.admit(float(gcfg['quiet_seconds'])):
                        admitted = True
                        break
                    if time.monotonic() >= deadline:
                        stats['rejected_busy'] += 1
                        return self.reply(503, {'error': 'shared_model_busy_or_identity_unknown'})
                    time.sleep(min(0.25, max(0, deadline - time.monotonic())))
                ident = ledger.reserve(reserved_tokens)  # durable BEFORE network dispatch
                if ident is None:
                    stats['rejected_budget'] += 1
                    return self.reply(429, {'error': 'daily_memory_token_budget_exhausted'})
                if job_ledger is not None:
                    job_deadline=job_ledger.authorize_dispatch(job_id,grant_id,payload_hash(json.loads(raw)),
                        prompt_tokens=reserved_tokens-cap,completion_cap=cap)
                    job_dispatched=True
                event.update(status='unknown', request_bytes=len(raw), max_tokens=cap,
                             prompt_tokens=reserved_tokens-cap, model=gcfg['model'],
                             endpoint_type='local-openai-compatible-direct',
                             tokenizer_identity=gcfg.get('tokenizer', {}).get('identity'))
                if job_ledger is not None:event.update(job_id=job_id,job_reservation_id=grant_id)
                request = urllib.request.Request(gcfg['backend'] + '/v1/chat/completions', data=raw,
                                                 headers={'Content-Type': 'application/json'}, method='POST')
                response_budget = min(300, max(1, float(gcfg.get('request_timeout_seconds', 120))))
                if job_deadline is not None:
                    response_budget=min(response_budget,max(0.001,job_deadline-time.time()))
                response_deadline = time.monotonic() + response_budget
                with urllib.request.urlopen(request, timeout=response_budget) as response:
                    body = _read_limited(response, MAX_RESPONSE_BYTES, response_deadline)
                if len(body) > MAX_RESPONSE_BYTES: raise ValueError('backend_response_limit')
                decoded = json.loads(body)
                observed = (decoded.get('usage') or {}).get('total_tokens') if isinstance(decoded, dict) and isinstance(decoded.get('usage'), dict) else None
                if isinstance(observed, int) and not isinstance(observed, bool) and observed >= 0:
                    event['observed_total_tokens'] = observed
                tokens = verified_usage(decoded, cap, reserved_tokens, reserved_tokens-cap)
                if job_ledger is not None:
                    job_ledger.settle(job_id,grant_id,decoded['usage']['prompt_tokens'],decoded['usage']['completion_tokens'])
                    job_dispatched=False
                event.update(status='completed', usage=decoded['usage'],
                             finish=[c.get('finish_reason') for c in decoded['choices']],
                             duration_ms=round((time.monotonic() - started) * 1000, 1))
                ledger.settle(ident, event, tokens)
                ident = None
                stats['completed'] += 1
                return self.reply(200, body)
            except JobStopped as exc:
                event.update(status='job_stopped',job_status=exc.status,reason=exc.reason)
                return self.reply(429,{'error':exc.reason,'job_status':exc.status})
            except urllib.error.HTTPError as exc:
                event.update(status='backend_error', http_status=exc.code)
                stats['backend_errors'] += 1
                return self.reply(502, {'error': 'backend_http_error', 'status': exc.code})
            except Exception as exc:
                event.update(status='unknown', error=type(exc).__name__)
                stats['backend_errors'] += 1
                return self.reply(503, {'error': 'backend_unavailable_or_unverified'})
            finally:
                try:
                    if ident is not None:
                        event['duration_ms'] = round((time.monotonic() - started) * 1000, 1)
                        ledger.settle(ident, event)
                    if job_dispatched:
                        try:job_ledger.unknown(job_id,grant_id,'gate_remote_outcome_unverified')
                        except JobStopped:pass
                finally:
                    if admitted: monitor.finish()
                    single.release()
    return H


def serve(cfg):
    from . import config as C
    g = cfg['llm_gate']
    if C.state_path(cfg, 'qualification-hard-stop').exists():
        raise SystemExit('candidate qualification hard stop; use a fresh reviewed attempt')
    key = C.secret(cfg, g['token_file'])
    monitor = SharedModelMonitor(g)
    stop = threading.Event()
    threading.Thread(target=monitor.run, args=(stop,), daemon=True).start()
    ledger = Ledger(C.state_path(cfg, 'llm-gate-ledger.jsonl'), g['daily_token_budget'], g.get('max_requests'))
    jobs=None
    if g.get('require_jobs'):
        from .job_budget import JobLedger
        jobs=JobLedger(g['job_ledger_path'],allowed_root=g['job_ledger_root'])
    stats = {'completed': 0, 'rejected_busy': 0, 'rejected_budget': 0, 'rejected_concurrency': 0, 'backend_errors': 0}
    server = None
    for attempt in range(120):
        try:
            server = ThreadingHTTPServer((g['listen_host'], g['listen_port']), make_handler(g, key, monitor, ledger, stats,jobs))
            break
        except OSError:
            time.sleep(5)
    if server is None: raise SystemExit('llm gate could not bind its bridge address')
    server.daemon_threads = True
    log.info(json.dumps({'event': 'llm_gate_ready', 'bind': f"{g['listen_host']}:{g['listen_port']}"}))
    try:
        server.serve_forever()
    finally:
        stop.set()
