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
import urllib.parse
import urllib.request
import uuid
from .native_tokens import NativeCounter

log = logging.getLogger('engmem.llmgate')
MAX_INPUT_BYTES = 256_000
MAX_RESPONSE_BYTES = 4_000_000
CLOUD_KIND = 'cloud-openai'
# A gate with no backend of its own: every call goes to a selection choice or a routed provider (2026-10-21: the
# hosted GLM base, its credential and tokenizer, were the last GLM dependency of a gate that serves local + Gemini).
ROUTED_BASE = 'routed'
CLOUD_WIRE_OPTIONS = {'thinking': {'type': 'enabled', 'clear_thinking': True}, 'reasoning_effort': 'low'}
# OpenCode's generate routes resolve the model in its config-directory Location without waiting for that
# Location's plugins to load its catalog (0.3 s after a boot, measured 2026-10-15). A model still missing
# after this is not in that catalog.
CATALOG_LOAD_SECONDS = 10
RETRY_TEMPERATURE_STEP = 0.2
RETRY_TEMPERATURE_MAX = 0.4
# OpenCode's reason for a model that answered without the forced structured call: the call is over and nothing reached the caller.
STRUCTURED_RESULT_MISSING = 'structured_result_missing'


def is_cloud(gcfg):
    return gcfg.get('backend_kind') == CLOUD_KIND


class CloudLaneMonitor:
    """Own-lane admission for a hosted backend.

    There is no shared local model, gateway or user traffic to observe; one
    memory call is in flight at a time and quiet_seconds spaces consecutive calls.
    """
    def __init__(self, gcfg):
        self.g = gcfg
        self.lock = threading.Lock()
        self.ours_inflight = False
        self.idle_since = time.monotonic() - float(gcfg['quiet_seconds'])
        self.identity_changes = 0
        self.collisions = 0
        self.last_sample = {'ready': True, 'mode': 'cloud_own_lane', 'model': gcfg['model']}

    def quiet_for(self):
        with self.lock:
            return 0.0 if self.ours_inflight else time.monotonic() - self.idle_since

    def admit(self, quiet_seconds):
        with self.lock:
            if self.ours_inflight or time.monotonic() - self.idle_since < quiet_seconds:
                return False
            self.ours_inflight = True
            return True

    def finish(self):
        with self.lock:
            self.ours_inflight = False
            self.idle_since = time.monotonic()

    def run(self, stop):
        stop.wait()


_CLOUD_TOKENIZERS = {}


def _cloud_count(text, spec):
    """Pinned CPU estimate of the request body; the hosted chat template is not reproduced."""
    key = (spec['path'], spec['sha256'])
    if key not in _CLOUD_TOKENIZERS:
        import hashlib
        from tokenizers import Tokenizer
        raw = Path(spec['path']).read_bytes()
        if hashlib.sha256(raw).hexdigest() != spec['sha256']:
            raise ValueError('cloud_tokenizer_changed')
        _CLOUD_TOKENIZERS[key] = Tokenizer.from_str(raw.decode())
    return len(_CLOUD_TOKENIZERS[key].encode(text, add_special_tokens=False).ids)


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


def _live_state(backend):
    """What a shared local model is doing. NInfer answers on /v1/load (its /metrics is Prometheus text, which would
    never parse and would leave the lane not ready for good, as it did from the 2026-11-05 cutover on). An engine
    without that route reports on /metrics, as Strata did."""
    try:
        requests = _get(backend + '/v1/load').get('requests')
    except urllib.error.HTTPError:
        return _get(backend + '/metrics').get('live') or {}
    if not isinstance(requests, dict):
        raise ValueError('load_shape')
    return {'state': 'idle' if not requests.get('admitted') else 'running', 'queued': requests.get('waiting') or 0,
            'admitted': requests.get('admitted')}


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
                live = _live_state(self.g['backend'])
                gw = _get(self.g['gateway_status'])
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
                # Through the gateway (a routed local provider), our own call is one of its active requests.
                own = 1 if self.ours_inflight and self.g.get('via_gateway') else 0
                gateway_busy = (gw.get('active_requests') or 0) - own > 0 or (gw.get('queued_requests') or 0) > 0
                queued = (live.get('queued') or 0) > 0
                busy = live.get('state') != 'idle' or queued or gateway_busy
                # A route's max_busy_lanes: its model has lanes of its own and the host queues memory calls as batch work
                # behind everyone (Core model-admission), so a retain waits for a free lane, not for silence. One person on
                # one lane kept any quiet window from arriving: no retain for an hour with three of four lanes idle
                # (2026-11-05). Reported lanes only; an engine that does not report them keeps the quiet rule.
                lanes = self.g.get('max_busy_lanes')
                admitted = live.get('admitted')
                by_lanes = type(lanes) is int and type(admitted) is int
                if by_lanes:
                    busy = queued or (gw.get('queued_requests') or 0) > 0 or admitted - (1 if self.ours_inflight else 0) > lanes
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
                    if not ready or (busy if by_lanes else gateway_busy or queued or (busy and not self.ours_inflight)):
                        self.last_foreign_busy = now
                    self.last_sample = {'at': now, 'ready': ready, 'busy': busy,
                                        'state': live.get('state'), 'queued': live.get('queued'), 'admitted': admitted,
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

    Completed usage belongs to admission day. Active/unknown reservations
    deduct from the daily budget only while they are younger than
    unknown_hold_days; older unsettled rows stop deducting because their
    remote outcome is unknowable after that horizon and a permanent hold
    would exhaust every future day's budget (observed 2026-10-27: 107
    unsettled rows held 9.6M of a 10M daily budget). No automatic refund of
    ambiguous remote outcomes and no midnight reset of unfinished requests
    inside the window.

    budget=None disables the aggregate balance entirely (user decision
    2026-10-27: a spendable balance must never gate memory writes). Usage is
    still recorded and settled exactly as before; only the rejection is
    gone. Per-call caps (JobLedger prompt/completion/deadline limits) are
    unchanged and remain the runaway protection.
    """
    UNLIMITED = 10 ** 15

    def __init__(self, path, budget, max_requests=None, unknown_hold_days=2):
        self.path = Path(path)
        if budget is not None and (not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0):
            raise ValueError('invalid_budget')
        self.budget = budget
        self.max_requests = max_requests
        if max_requests is not None and (not isinstance(max_requests, int) or isinstance(max_requests, bool) or max_requests <= 0):
            raise ValueError('invalid_request_budget')
        if not isinstance(unknown_hold_days, int) or isinstance(unknown_hold_days, bool) or not 0 <= unknown_hold_days <= 30:
            raise ValueError('invalid_unknown_hold_days')
        self.unknown_hold_days = unknown_hold_days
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
        # day=? keeps today's own usage counted whatever its state; unsettled
        # rows hold only inside the hold window (ISO dates compare lexically).
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=self.unknown_hold_days)).strftime('%Y-%m-%d')
        spent += db.execute(
            "SELECT coalesce(sum(charged),0) FROM reservation"
            " WHERE day=? OR (state IN ('reserved','unknown') AND day>=?)", (day, cutoff)).fetchone()[0]
        # Unlimited reports a spendable number so /internal/status consumers
        # (deliver's budget_remaining check) keep a positive figure; accounting
        # is unaffected and `spent` above stays exact for observability.
        if self.budget is None:
            return self.UNLIMITED - spent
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

    def settle(self, ident, event, verified_tokens=None, *, rejected=False):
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
                state, charged = ('rejected' if rejected else 'completed'), verified_tokens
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


MODEL_REF = re.compile(r'([^/\s#]+)/([^\s#]+)(?:#([A-Za-z0-9_-]+))?')
CHOICE_KINDS = ('direct', 'local')
OPENCODE_KIND = 'opencode'
LOCAL_KIND = 'local'

# OpenCode's language-class weighted estimate for models without an offline tokenizer
# (packages/core/src/tokenizer/weighted.ts, fitted 2026-09-24 as the per-class maximum over the
# Qwen3.8, GLM-5.3 and DeepSeek-V4 tokenizers). Its lowest whole-session estimate/exact ratio was
# 0.878, so dividing by that floor bounds the exact count from above.
WEIGHTS = {'space': 0.01, 'newline': 0.59, 'whitespaceRun': 0.367, 'asciiLetter': 0.191, 'digit': 1.305,
           'asciiPunctuation': 0.703, 'han': 0.731, 'kanaHangul': 1, 'otherLetter': 0.426, 'other': 0.851,
           'alphanumericSwitch': 0.196}
VALIDATED_FLOOR = 0.878
# Unicode White_Space, the set JavaScript's \p{White_Space} matches (Python's isspace() differs).
WHITE_SPACE = frozenset([*range(0x09, 0x0e), 0x20, 0x85, 0xa0, 0x1680, *range(0x2000, 0x200b),
                         0x2028, 0x2029, 0x202f, 0x205f, 0x3000])


def weighted_count(text):
    """Exactly OpenCode's TokenizerWeighted.count."""
    import math
    import unicodedata
    total, previous_space, previous_alnum = 0.0, False, 0
    for char in text:
        code = ord(char)
        space = code in WHITE_SPACE
        if space and not previous_space:
            total += WEIGHTS['whitespaceRun']
        previous_space = space
        alnum = 1 if 97 <= code <= 122 else 2 if 65 <= code <= 90 else 3 if 48 <= code <= 57 else 0
        if alnum and previous_alnum and alnum != previous_alnum:
            total += WEIGHTS['alphanumericSwitch']
        previous_alnum = alnum
        if code in (10, 13):
            total += WEIGHTS['newline']
        elif space:
            total += WEIGHTS['space']
        elif code < 128:
            total += (WEIGHTS['asciiLetter'] if 97 <= code <= 122 or 65 <= code <= 90
                      else WEIGHTS['digit'] if 48 <= code <= 57 else WEIGHTS['asciiPunctuation'])
        elif (0x3400 <= code <= 0x9fff or 0xf900 <= code <= 0xfaff or 0x20000 <= code <= 0x3ffff
              or 0x3000 <= code <= 0x303f or 0xff00 <= code <= 0xffef):
            total += WEIGHTS['han']
        elif 0x3040 <= code <= 0x30ff or 0xac00 <= code <= 0xd7af or 0x1100 <= code <= 0x11ff:
            total += WEIGHTS['kanaHangul']
        else:
            total += WEIGHTS['otherLetter'] if unicodedata.category(char)[0] in 'LMN' else WEIGHTS['other']
    return math.ceil(total)


def weighted_bound(text):
    import math
    return math.ceil(weighted_count(text) / VALIDATED_FLOOR)


def free_model(model):
    """Every price tier costs nothing for input and output: the TUI's memoryFree rule."""
    cost = model.get('cost') if isinstance(model, dict) else None
    return (isinstance(cost, list) and bool(cost)
            and all(isinstance(t, dict) and t.get('input') == 0 and t.get('output') == 0 for t in cost))


class SelectionRejected(ValueError):
    """The user's memory model pick names nothing this gate serves; no request is sent."""


class OpenCode:
    """The running OpenCode server: its model catalog, and its chat endpoint for routed providers.

    The registration file names the server URL and its password; both are read per use because an
    owner restart rewrites them.
    """
    def __init__(self, ocfg):
        self.registry, self.directory = Path(ocfg['registry']), ocfg['catalog_directory']
        self.ttl = float(ocfg.get('catalog_seconds', 30))
        self.lock = threading.Lock()
        self.cached = None
        self.recheck_at = None

    def registration(self):
        data = json.loads(self.registry.read_text())
        if not isinstance(data, dict) or not isinstance(data.get('url'), str) or not isinstance(data.get('password'), str):
            raise ValueError('opencode_registration_invalid')
        return data['url'].rstrip('/'), {'Authorization': 'Basic ' + __import__('base64').b64encode(
            ('opencode:' + data['password']).encode()).decode()}

    def model(self, provider, model_id):
        with self.lock:
            now = time.monotonic()
            if (self.cached is None or now - self.cached[0] > self.ttl
                    or (self.recheck_at is not None and now >= self.recheck_at)):
                self._fetch()
                self.recheck_at = None
            found = self.cached[1].get((provider, model_id))
            # A catalog read while OpenCode was still loading the config Location lacks its configured providers
            # (2026-10-20: local-qwen-auto/flash rejected as not in the catalog, then served a moment later). A miss
            # makes the catalog be read again a second later instead of after the whole TTL; a model that is really
            # absent stays rejected, at one catalog read per second while it is picked.
            if found is None and self.recheck_at is None:
                self.recheck_at = time.monotonic() + 1
            return found

    def _fetch(self):
        try:
            url, headers = self.registration()
            query = urllib.parse.urlencode({'location[directory]': self.directory})
            request = urllib.request.Request(url + '/api/model?' + query, headers=headers)
            deadline = time.monotonic() + 5
            with urllib.request.urlopen(request, timeout=5) as response:
                data = json.loads(_read_limited(response, 8_000_000, deadline)).get('data')
            if not isinstance(data, list):
                raise ValueError('opencode_catalog_shape')
            self.cached = (time.monotonic(), {(m.get('providerID'), m.get('id')): m for m in data if isinstance(m, dict)})
        except (OSError, ValueError, KeyError) as exc:
            raise SelectionRejected('opencode_catalog_unavailable') from exc


class ModelSelection:
    """The user's machine-wide memory model pick (OpenCode's bottom-bar Memory item).

    The controls file holds {"model": "provider/model#variant"}; no model key means the
    configured default. Served models are either configured choices (a hosted backend with its
    credential, or the local Qwen behind its gateway; each with the pinned tokenizer that bounds
    the prompt and the wire options for every Thinking variant) or models of a routed provider,
    which OpenCode itself calls with its own credentials and protocols (filter "all", or "free":
    every price tier zero in OpenCode's live catalog). A pick outside that set is rejected, never
    replaced by the default.
    """
    def __init__(self, scfg, credentials, opencode=None):
        self.controls, self.status = Path(scfg['controls']), Path(scfg['status'])
        self.choices, self.credentials = scfg['choices'], credentials
        self.routes, self.families = scfg.get('routes', {}), scfg.get('tokenizer_families', {})
        self.opencode = opencode
        models = [c['model'] for c in self.choices.values()]
        if len(set(models)) != len(models) or any('/' in m for m in models):
            raise ValueError('memory_model_ids_must_be_unique_without_slash')
        for ref, choice in self.choices.items():
            if (not MODEL_REF.fullmatch(ref) or '#' in ref or choice.get('kind', 'direct') not in CHOICE_KINDS
                    or choice['default_variant'] not in choice['variants']):
                raise ValueError('invalid_memory_model_choice')
            if choice.get('kind', 'direct') == 'direct' and not credentials.get(ref):
                raise ValueError('memory_model_credential_required')
        if any(not re.fullmatch(r'[^/\s#]+', p) or r.get('filter') not in ('all', 'free') for p, r in self.routes.items()):
            raise ValueError('invalid_memory_model_route')
        if set(self.routes) & {ref.split('/')[0] for ref in self.choices}:
            raise ValueError('memory_model_route_overlaps_choice')
        if self.routes and opencode is None:
            raise ValueError('memory_model_routes_require_opencode')
        self.lock = threading.Lock()
        self.published = None
        if not isinstance(scfg['default'], str) or not MODEL_REF.fullmatch(scfg['default']):
            raise ValueError('invalid_memory_model_default')
        self.default_ref = scfg['default']
        # Production order of memory backends (local first, then Gemini): tried in turn when an earlier one cannot
        # serve a retain. The pick (controls) always comes first.
        self.fallback = list(scfg.get('fallback') or [])
        if any(not isinstance(ref, str) or not MODEL_REF.fullmatch(ref) for ref in self.fallback):
            raise ValueError('invalid_memory_model_fallback')
        # A configured choice resolves now (its errors are configuration errors); a routed default resolves on use,
        # so a gate starting before OpenCode has its catalog still starts.
        if self.default_ref.split('#')[0] in self.choices:
            self.resolve(self.default_ref)
        elif self.default_ref.split('/')[0] not in self.routes:
            raise SelectionRejected('memory_model_not_served')

    @property
    def default(self):
        return self.resolve(self.default_ref)

    def _default_label(self):
        try:
            return self.default['ref']
        except SelectionRejected:
            return self.default_ref

    def candidates(self):
        """The pick, then the production fallback order, each backend once."""
        try:
            pick = self._pick()
        except SelectionRejected:
            pick = None
        first = pick or self.default_ref
        seen, out = set(), []
        for ref in [first, *self.fallback]:
            base = ref.split('#')[0]
            if base not in seen:
                seen.add(base)
                out.append(ref)
        return out

    def resolve(self, text):
        match = MODEL_REF.fullmatch(text) if isinstance(text, str) else None
        if not match:
            raise SelectionRejected('memory_model_ref_invalid')
        provider, model_id, variant = match.groups()
        ref = provider + '/' + model_id
        choice = self.choices.get(ref)
        if choice is not None:
            variant = variant or choice['default_variant']
            if variant not in choice['variants']:
                raise SelectionRejected('memory_model_variant_not_served')
            kind = choice.get('kind', 'direct')
            return {'kind': kind, 'ref': ref + '#' + variant, 'choice': ref, 'model': choice['model'],
                    'backend': choice['backend'], 'tokenizer': choice['tokenizer'], 'wire': choice['variants'][variant],
                    'headers': choice.get('headers', {}), 'key': self.credentials.get(ref),
                    **({'gateway_status': choice['gateway_status'], 'gateway_model': choice['gateway_model'],
                        'quiet_seconds': choice['quiet_seconds']} if kind == LOCAL_KIND else {})}
        route = self.routes.get(provider)
        if route is None:
            raise SelectionRejected('memory_model_not_served')
        model = self.opencode.model(provider, model_id)
        if model is None or model.get('enabled') is False or model.get('status') == 'deprecated':
            raise SelectionRejected('memory_model_not_in_opencode_catalog')
        if route['filter'] == 'free' and not free_model(model):
            raise SelectionRejected('memory_model_not_free')
        variants = [v.get('id') for v in model.get('variants') or [] if isinstance(v, dict)]
        if variant is not None and variant not in variants:
            raise SelectionRejected('memory_model_variant_not_served')
        return {'kind': OPENCODE_KIND, 'ref': ref + ('#' + variant if variant else ''), 'choice': ref, 'model': ref,
                'provider': provider, 'id': model_id, 'variant': variant, 'tokenizer': self.families.get(ref),
                # A model with Thinking variants reasons at its own default when the pick names none.
                'default_thinks': any(v not in (None, 'none') for v in variants)}

    def _pick(self):
        try:
            data = json.loads(self.controls.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise SelectionRejected('memory_controls_unreadable')
        if not isinstance(data, dict):
            raise SelectionRejected('memory_controls_unreadable')
        return data.get('model')

    def current(self):
        try:
            pick = self._pick()
            selected = self.default if pick is None else self.resolve(pick)
        except SelectionRejected as exc:
            self.publish(None, str(exc))
            raise
        # Catalog/status reads are not successful model calls. Preserve the
        # current pick's failed-output status until an actual success or change.
        if self.published is None or self.published.get('active') != selected['ref']:
            self.publish(selected['ref'], None)
        return selected

    def for_payload(self, value):
        """A job round keeps the model its reservation was granted for, across a later pick."""
        model = value.get('model') if isinstance(value, dict) else None
        current = self.current()
        if model == current['model']:
            return current
        for ref, choice in self.choices.items():
            if choice['model'] == model:
                return self.resolve(ref)
        if isinstance(model, str) and MODEL_REF.fullmatch(model) and '#' not in model and model.split('/')[0] in self.routes:
            return self.resolve(model)
        return current

    def report(self, selected, failure=None):
        """The active pick's last call outcome: a failure shows in the bar until the next success."""
        self.publish(selected['ref'], failure)

    def publish(self, active, error):
        state = {'active': active, 'error': error}
        with self.lock:
            if state == self.published:
                return
            body = {'schema': 'engineering-memory-model-selection/2',
                    'default': self._default_label(),
                    'selectable': {ref: sorted(c['variants']) for ref, c in self.choices.items()},
                    'routes': {p: {'filter': r['filter']} for p, r in self.routes.items()},
                    **state}
            try:
                self.status.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.status.with_name(self.status.name + '.tmp')
                temporary.write_text(json.dumps(body, indent=2) + '\n')
                os.replace(temporary, self.status)
                self.published = state
            except OSError:
                log.error('memory_model_status_unwritable')

    def gate_config(self, gcfg, selected):
        if selected['kind'] == OPENCODE_KIND:
            return {**gcfg, 'backend_kind': OPENCODE_KIND, 'model': selected['model'], 'tokenizer': selected['tokenizer']}
        if selected['kind'] == LOCAL_KIND:
            return {**gcfg, 'backend_kind': LOCAL_KIND, 'backend': selected['backend'], 'model': selected['model'],
                    'tokenizer': selected['tokenizer'], 'gateway_status': selected['gateway_status'],
                    'gateway_model': selected['gateway_model'], 'quiet_seconds': selected['quiet_seconds']}
        return {**gcfg, 'backend_kind': CLOUD_KIND, 'backend': selected['backend'],
                'model': selected['model'], 'tokenizer': selected['tokenizer']}


def require_model_config(gcfg):
    from . import config as C
    scfg = gcfg.get('selection')
    if scfg is None:
        C.gate_model(gcfg)
        if not is_cloud(gcfg):
            gateway_model = gcfg.get('gateway_model')
            if not isinstance(gateway_model, str) or not gateway_model.strip():
                raise ValueError('memory_gateway_model_configuration_required')
        return
    if not isinstance(scfg, dict) or not isinstance(scfg.get('default'), str) or not scfg['default'].strip():
        raise ValueError('memory_selection_default_configuration_required')


def load_selection(cfg, gcfg):
    from . import config as C
    require_model_config(gcfg)
    scfg = gcfg.get('selection')
    if scfg is None:
        return None
    if not is_cloud(gcfg) and gcfg.get('backend_kind') != ROUTED_BASE:
        raise SystemExit('memory model selection requires a hosted or routed base')
    credentials = {ref: C.secret(cfg, c['credential_file']) for ref, c in scfg['choices'].items()
                   if c.get('kind', 'direct') == 'direct'}
    return ModelSelection(scfg, credentials, OpenCode(scfg['opencode']) if scfg.get('routes') else None)


def retry_temperature(attempt):
    """Temperature for a retain's attempt. The first is deterministic. Sending the same prompt at 0 again returns the same
    answer, so a document whose answer was unusable would use up every attempt on one answer (2026-11-05)."""
    return round(min(RETRY_TEMPERATURE_MAX, RETRY_TEMPERATURE_STEP * max(0, attempt - 1)), 3)


def prepare_payload(value, gcfg, *, temperature=0):
    from . import config as C
    model = C.gate_model(gcfg)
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
    if not 0 < cap <= 65536:
        raise ValueError('invalid_output_limit')
    if value.get('n', 1) != 1 or value.get('best_of', 1) != 1:
        raise ValueError('single_completion_required')
    payload = {k: value[k] for k in ('messages', 'tools', 'tool_choice', 'response_format', 'stop') if k in value}
    payload.update(model=model, stream=False, temperature=temperature, max_tokens=cap)
    if gcfg.get('backend_kind') == OPENCODE_KIND:
        return _opencode_payload(payload, gcfg, cap)
    if is_cloud(gcfg):
        return _cloud_payload(payload, gcfg, cap)
    payload.update(chat_template_kwargs={'enable_thinking': False})
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('input_limit')
    prompt_tokens = NativeCounter(gcfg.get('tokenizer')).count(payload)
    if prompt_tokens > int(gcfg.get('max_prompt_tokens', 12000)):
        raise ValueError('prompt_token_limit')
    return raw, cap, prompt_tokens + cap


def _cloud_payload(payload, gcfg, cap):
    """Hosted OpenAI-compatible request; json_schema is sent as json_object plus the exact schema text.

    The whole conservative prompt cap is reserved because the provider's chat
    template is not reproduced locally; actual provider usage is still verified.
    """
    response_format = payload.get('response_format') or {}
    if response_format.get('type') == 'json_schema':
        envelope = response_format.get('json_schema')
        if not isinstance(envelope, dict) or not isinstance(envelope.get('schema'), dict):
            raise ValueError('whole_json_schema_required')
        schema = json.dumps(envelope['schema'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        payload['messages'] = [{'role': 'system', 'content': 'Return one JSON object satisfying this exact JSON schema: ' + schema},
                               *payload['messages']]
        payload['response_format'] = {'type': 'json_object'}
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('input_limit')
    limit = int(gcfg.get('max_prompt_tokens', 12000))
    if _cloud_count(raw.decode(), gcfg['tokenizer']) > limit:
        raise ValueError('prompt_token_limit')
    return raw, cap, limit + cap


def prepare_selected_payload(value, gcfg, selected, *, retain_job=False, reserving=False, temperature=0):
    """Plan one shared output cap; the existing job ledger reserves it in full.

    The visible/base request is unchanged when headroom is absent. A grant
    already carries the planned total, so dispatch never adds it a second time.
    The provider controls how it divides that total between reasoning and JSON.
    """
    from .config import output_limits
    base, extra = output_limits(gcfg)
    wire = (selected or {}).get('wire') or {}
    enabled = (wire.get('thinking') or {}).get('type') == 'enabled'
    kind = (selected or {}).get('kind')
    # A routed pick's Thinking variant (any but OpenCode's "none") reasons inside the same output cap.
    # 2026-10-21: a bare local-qwen-auto/flash pick reasoned at the engine's default inside Hindsight's 3 200-token retain
    # cap; every answer ended at the cap (finish length) and every retain failed. A pick naming no variant on a model
    # that has Thinking variants reasons like one, so it gets the same headroom.
    thinking = ((kind == 'direct' and enabled and wire.get('reasoning_effort') in ('high', 'max'))
                or (kind == OPENCODE_KIND and selected.get('variant') not in (None, 'none'))
                or (kind == OPENCODE_KIND and selected.get('variant') is None and selected.get('default_thinks')))
    use_extra = retain_job and extra > 0 and thinking
    if not use_extra:
        return prepare_payload(value, gcfg, temperature=temperature)
    effective = {**gcfg, 'max_tokens': base + extra}
    if reserving:
        raw, visible, _ = prepare_payload(value, gcfg, temperature=temperature)
        value = {**json.loads(raw), 'max_tokens': visible + extra}
    return prepare_payload(value, effective, temperature=temperature)


def _opencode_payload(payload, gcfg, cap):
    """A routed-provider request: OpenCode lowers it to the model's own protocol.

    The prompt is bounded with the model's pinned tokenizer when OpenCode pins one, otherwise with
    the weighted estimate over its validated floor; the whole cap is reserved and the provider's
    own usage is verified afterwards.
    """
    if 'stop' in payload:
        raise ValueError('stop_sequences_unsupported_on_opencode_route')
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('input_limit')
    limit = int(gcfg.get('max_prompt_tokens', 12000))
    text = raw.decode()
    if (_cloud_count(text, gcfg['tokenizer']) if gcfg.get('tokenizer') else weighted_bound(text)) > limit:
        raise ValueError('prompt_token_limit')
    return raw, cap, limit + cap


def _text(content):
    if content is None or isinstance(content, str):
        return content
    return ''.join(part['text'] for part in content)


def opencode_request(selection, selected, payload, session):
    """The chat-completions payload as OpenCode's generate.chat input (same messages, tools, caps)."""
    url, headers = selection.opencode.registration()
    messages = []
    for message in payload['messages']:
        item = {'role': 'system' if message['role'] == 'developer' else message['role'], 'content': _text(message.get('content'))}
        if message.get('tool_calls'):
            item['tool_calls'] = [{'id': call['id'], 'type': 'function',
                                   'function': {'name': call['function']['name'], 'arguments': call['function'].get('arguments') or '{}'}}
                                  for call in message['tool_calls']]
        if message.get('tool_call_id'):
            item['tool_call_id'] = message['tool_call_id']
        messages.append(item)
    model = {'providerID': selected['provider'], 'id': selected['id'], **({'variant': selected['variant']} if selected['variant'] else {})}
    body = {'model': model, 'messages': messages, 'maxTokens': payload['max_tokens'], 'temperature': payload['temperature'], 'session': session,
            # A model that cannot enforce the cap still runs; the answer says so and the overrun is accepted only then.
            'controls': 'advisory'}
    if payload.get('tools'):
        body['tools'] = [{'type': 'function', 'function': {k: tool['function'][k] for k in ('name', 'description', 'parameters') if k in tool['function']}}
                         for tool in payload['tools']]
    choice = payload.get('tool_choice')
    if isinstance(choice, str):
        body['toolChoice'] = choice
    elif isinstance(choice, dict):
        body['toolChoice'] = {'type': 'function', 'function': {'name': choice['function']['name']}}
    if payload.get('response_format'):
        body['responseFormat'] = payload['response_format']
    data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    return urllib.request.Request(url + '/api/experimental/generate/chat', data=data, method='POST',
                                  headers={**headers, 'Content-Type': 'application/json'})


# What a retain fact says when a detail is unknown, as the extraction schema words it.
FACT_DETAILS = ('when', 'where', 'who', 'why')
FACT_TYPES = ('world', 'assistant')


def _shape_of(value, shape, definitions, depth=0):
    """The object or array branch of a JSON schema that describes `value`, following $ref and anyOf, else None."""
    if depth > 64 or not isinstance(shape, dict):
        return None
    reference = shape.get('$ref')
    if reference:
        return _shape_of(value, definitions.get(reference.rsplit('/', 1)[-1]), definitions, depth + 1)
    for branch in shape.get('anyOf') or shape.get('oneOf') or ():
        found = _shape_of(value, branch, definitions, depth + 1)
        if found is not None and (('properties' in found) == isinstance(value, dict)):
            return found
    return shape if ('properties' in shape or 'items' in shape) else None


def _prune(value, shape, definitions, stray, depth=0):
    """`value` holding only what the schema declares; each dropped key counted in `stray`."""
    found = _shape_of(value, shape, definitions)
    if found is None or depth > 64:
        return value
    if isinstance(value, dict) and 'properties' in found:
        kept = {}
        for key, child in value.items():
            if key in found['properties']:
                kept[key] = _prune(child, found['properties'][key], definitions, stray, depth + 1)
            else:
                stray[key] = stray.get(key, 0) + 1
        return kept
    if isinstance(value, list):
        return [_prune(child, found.get('items'), definitions, stray, depth + 1) for child in value]
    return value


def _usable_fact(fact):
    what = fact.get('what') if isinstance(fact, dict) else None
    return isinstance(what, str) and what.strip() and what.strip().upper() != 'N/A' and fact.get('fact_type') in FACT_TYPES


def _relations_kept(relations, position, renumbered):
    """The relations of the fact now at `position` that still point at an earlier fact, by its new number."""
    kept = []
    for item in relations:
        target = item.get('target_index') if isinstance(item, dict) else None
        if type(target) is int and renumbered.get(target, position) < position and item.get('relation_type') == 'caused_by':
            kept.append({**item, 'target_index': renumbered[target]})
    return kept


def conform_facts(document, schema):
    """(document, report) of a retain answer brought to its schema, or (document, None) if there is nothing to do or it
    cannot be done. The model's own words are never changed and nothing is made up.

    A grammar is not available on the path: OpenCode lowers a json_schema request to a forced tool call, which frames the
    answer but does not hold the arguments to the schema (2026-11-05, traced to Bonsai: a stray field in a tool call passes).
    One stray key lost a whole document to engmem_retain_unrecognized_schema_field, and at temperature 0 its retries repeated
    the same answer. So: keys the schema does not declare are dropped, unknown details take the schema's own "N/A", and an
    object that states no fact (tool output the model copied, as {"waitedMs":..,"navError":..}) is left out. Whatever is left
    out remains in the evidence the document was made from. No fact left at all is not an answer: it comes back as it came."""
    original = document
    if not isinstance(document, dict) or not isinstance(schema, dict):
        return document, None
    unwrapped = False
    if isinstance(document.get('facts'), str):
        # A tool call whose array came as a JSON string (1 of 40 real documents, 2026-11-05).
        try:
            inner = json.loads(document['facts'])
        except ValueError:
            return document, None
        if isinstance(inner, list):
            document, unwrapped = {**document, 'facts': inner}, True
    if not isinstance(document.get('facts'), list):
        return original, None
    definitions = schema.get('$defs') or {}
    stray = {}
    pruned = _prune(document, schema, definitions, stray)
    facts, dropped, filled, relations = [], 0, 0, 0
    renumbered = {}
    for number, fact in enumerate(pruned['facts']):
        if _usable_fact(fact):
            renumbered[number] = len(renumbered)
    for fact in pruned['facts']:
        if not _usable_fact(fact):
            dropped += 1
            continue
        fact = dict(fact)
        for detail in FACT_DETAILS:
            if not isinstance(fact.get(detail), str) or not fact[detail].strip():
                fact[detail] = 'N/A'
                filled += 1
        if not isinstance(fact.get('entities'), list) or any(type(entity) is not str for entity in fact['entities']):
            entities = fact.get('entities') if isinstance(fact.get('entities'), list) else []
            fact['entities'] = [entity for entity in entities if type(entity) is str]
            filled += 1
        if isinstance(fact.get('causal_relations'), list):
            kept = _relations_kept(fact['causal_relations'], len(facts), renumbered)
            relations += len(fact['causal_relations']) - len(kept)
            renumbering = any(a['target_index'] != b.get('target_index') for a, b in zip(kept, fact['causal_relations']))
            if renumbering or len(kept) != len(fact['causal_relations']):
                fact['causal_relations'] = kept
        facts.append(fact)
    if not facts and pruned['facts']:
        return original, None
    if not (stray or dropped or filled or relations or unwrapped):
        return document, None
    report = {'facts': len(facts), 'dropped_facts': dropped, 'filled': filled, 'dropped_relations': relations, 'unwrapped': unwrapped,
              # Field names only, never the model's text, and only ones shaped like a field name.
              'stray': {key[:40]: count for key, count in sorted(stray.items())[:16] if re.fullmatch(r'[\w.$-]{1,64}', key)},
              'stray_count': sum(stray.values())}
    return {**pruned, 'facts': facts}, report


def conform_completion(body, response_format):
    """A completion body with its content brought to the request's schema; (body, None) when unchanged."""
    envelope = (response_format or {}).get('json_schema') if isinstance(response_format, dict) else None
    schema = envelope.get('schema') if isinstance(envelope, dict) else None
    if not isinstance(schema, dict):
        return body, None
    try:
        completion = json.loads(body)
        message = completion['choices'][0]['message']
        document, report = conform_facts(json.loads(message['content']), schema)
        if report is None:
            return body, None
        message['content'] = json.dumps(document, ensure_ascii=False)
        return json.dumps(completion, ensure_ascii=False).encode(), report
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        return body, None


JSON_FENCE = re.compile(r'```(?:json)?[ \t]*\n(.*)\n```', re.DOTALL)


def unfenced_json(content):
    """The JSON object a whole answer wraps in one markdown fence, else None. 2026-10-21: a model that cannot
    enforce response_format (agy has no JSON mode) answers a JSON request with ```json ... ```; the retain policy
    reads content as strict JSON, so a complete, correct answer was refused at char 0 and paid for again. Only an
    answer that is exactly one fence around one JSON object qualifies; anything else is left as it came."""
    match = JSON_FENCE.fullmatch(content.strip()) if isinstance(content, str) else None
    if not match:
        return None
    inner = match.group(1).strip()
    try:
        return inner if isinstance(json.loads(inner), dict) else None
    except ValueError:
        return None


def opencode_completion(body, selected, *, json_requested=False):
    """OpenCode's chat result as a chat completion; the provider's own usage, never an estimate. A JSON request
    answered as one fenced JSON object gets the object as its content, and the completion says so
    (content_normalized, recorded by the gate and not passed on)."""
    data = json.loads(body).get('data')
    if not isinstance(data, dict) or not isinstance(data.get('message'), dict):
        raise ValueError('invalid_opencode_response')
    answered = data.get('model') or {}
    if (answered.get('providerID'), answered.get('id'), answered.get('variant')) != (selected['provider'], selected['id'], selected['variant']):
        raise ValueError('opencode_response_model_mismatch')
    completion = {'id': 'opencode-' + uuid.uuid4().hex, 'object': 'chat.completion', 'model': selected['model'],
                  'choices': [{'index': 0, 'message': data['message'], 'finish_reason': data.get('finishReason')}]}
    if isinstance(data.get('generationControls'), dict):
        completion['generation_controls'] = data['generationControls']
    unfenced = unfenced_json(data['message'].get('content')) if json_requested else None
    if unfenced is not None:
        completion['choices'][0]['message'] = {**data['message'], 'content': unfenced}
        completion['content_normalized'] = 'markdown_json_fence'
    usage = data.get('usage')
    if isinstance(usage, dict) and all(isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool)
                                       for k in ('inputTokens', 'outputTokens')):
        completion['usage'] = {'prompt_tokens': usage['inputTokens'], 'completion_tokens': usage['outputTokens'],
                               'total_tokens': usage['inputTokens'] + usage['outputTokens']}
    return completion


def _http_body(exc):
    """OpenCode's error body; the body is a stream, so it is read once and kept."""
    if 'opencode_body' not in vars(exc):
        try:
            body = json.loads(exc.read(65536))
        except (OSError, ValueError, AttributeError):
            body = None
        exc.opencode_body = body if isinstance(body, dict) else None
    return exc.opencode_body


def _http_message(exc):
    message = (_http_body(exc) or {}).get('message')
    return message if isinstance(message, str) else None


def typed_failure(exc):
    """OpenCode's typed provider failure (core .28 generate.chat), if the error carries one."""
    failure = (_http_body(exc) or {}).get('failure')
    if (isinstance(failure, dict) and failure.get('generation') in ('none', 'unknown')
            and isinstance(failure.get('category'), str)):
        return {k: failure[k] for k in ('category', 'generation', 'reason', 'retryAfterMs', 'status') if k in failure}
    return None


def routed_session(job_id):
    """A stable OpenCode session per job, in OpenCode's own form so it reaches the provider unchanged (the agy
    gateway logs it with each call's timings)."""
    import hashlib
    return 'ses_' + hashlib.sha256((job_id or uuid.uuid4().hex).encode()).hexdigest()


def catalog_not_loaded(exc, selected):
    """OpenCode found no such model before sending anything: its generate Location's catalog is still loading."""
    return exc.code == 400 and _http_message(exc) == 'Model unavailable: %s/%s' % (selected['provider'], selected['id'])


def backend_failure(exc, routed):
    """A short, secret-free reason for the bar: OpenCode relays the provider's own message."""
    reason = 'memory_model_http_%d' % exc.code
    if routed:
        message = _http_message(exc)
        if message:
            reason += ': ' + re.sub(r'\s+', ' ', message)[:160]
    return reason


def verified_usage(decoded, cap, reservation, expected_prompt_tokens=None, *, overrun_allowed=False):
    """Total tokens of a verified answer. overrun_allowed: the backend cannot enforce the output cap (a routed model
    behind OpenCode, e.g. the agy bridge declares maxTokens unsupported and continues on its own) and reports its own
    usage; output over the cap is then a known overrun, charged as reported, provided the prompt fit its reservation."""
    if not isinstance(decoded, dict) or not isinstance(decoded.get('choices'), list) or len(decoded['choices']) != 1:
        raise ValueError('invalid_backend_response')
    usage = decoded.get('usage')
    if not isinstance(usage, dict):
        raise ValueError('missing_usage')
    values = [usage.get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')]
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in values):
        raise ValueError('invalid_usage')
    if values[0] + values[1] != values[2]:
        raise ValueError('usage_bound_violation')
    if values[1] > cap or values[2] > reservation:
        if not overrun_allowed or values[0] > reservation - cap:
            raise ValueError('usage_bound_violation')
    if expected_prompt_tokens is not None and values[0] != expected_prompt_tokens:
        raise ValueError('production_tokenizer_count_mismatch')
    return values[2]


# Provider answers that reject a request before any generation (rate limit / quota, auth, malformed or oversize
# request). Such a call consumed nothing: it is settled at zero, not recorded as an unknown outcome (2026-10-21: a
# quota-exhausted provider answered 429 to every retain; each call was charged its full reservation and left its job
# AMBIGUOUS, and delivery quarantined every retain for manual reconciliation).
DEFINITE_REJECTIONS = frozenset({400, 401, 402, 403, 404, 413, 422, 429})
# Of those, the ones that refuse the backend as a whole (quota / rate limit, credentials, unknown model) rather than
# this one request: callers hold off (doubling, REJECTION_BACKOFF seconds) and delivery does not count the attempt.
BACKEND_REJECTIONS = frozenset({401, 402, 403, 404, 429})
REJECTION_BACKOFF = (30.0, 900.0)
# The caller's (Hindsight's) own wall-clock limit for one call, client_timeout_seconds, starts when it reserves the
# call. The gate stops this long before it: an answer that arrives after the caller gave up cannot be delivered, and
# the call would hold the single flight for nothing (2026-10-21: Hindsight gives up at 240 s, the gate waited 300 s, so
# every hung call kept the single flight for another minute with nobody waiting).
CLIENT_DEADLINE_MARGIN = 5.0
# Longest a backend response is awaited.
RESPONSE_CAP_SECONDS = 300.0


def make_handler(gcfg, key, monitor, ledger, stats, job_ledger=None, backend_key=None, selection=None, local_monitor=None,
                 shared_lanes=None):
    from .job_budget import JobStopped, payload_hash
    single = threading.Lock()
    shared_lanes = shared_lanes or {}
    # Per backend (selection ref): its last refusal or 5xx and until when callers should not dispatch to it (doubling
    # backoff, the provider's Retry-After when longer, cleared by its next success).
    rejecting = {}

    def hold(ref, status, retry_after_s=None):
        state = rejecting.get(ref) or {'delay': 0.0}
        delay = min(REJECTION_BACKOFF[1], max(REJECTION_BACKOFF[0], state['delay'] * 2, retry_after_s or 0))
        rejecting[ref] = {'status': status, 'until': time.monotonic() + delay, 'delay': delay}

    def lane_for(sel):
        """The admission lane and its quiet time for a call to `sel`."""
        if sel is not None and sel.get('kind') == LOCAL_KIND and local_monitor is not None:
            return local_monitor, float(selection.gate_config(gcfg, sel).get('quiet_seconds', gcfg['quiet_seconds']))
        if sel is not None and sel.get('kind') == OPENCODE_KIND and sel.get('provider') in shared_lanes:
            lane = shared_lanes[sel['provider']]
            return lane, float(lane.g.get('quiet_seconds', gcfg['quiet_seconds']))
        return monitor, float(gcfg['quiet_seconds'])

    def current():
        """The active pick (None without a selection) and why it cannot be served, if it cannot."""
        if selection is None:
            return None, None
        try:
            return selection.current(), None
        except SelectionRejected as exc:
            return None, str(exc)

    def backend_rejecting(sel):
        ref = sel['ref'] if sel is not None else (gcfg['model'] if selection is None else None)
        state = rejecting.get(ref)
        remaining = (state['until'] - time.monotonic()) if state else 0
        if remaining <= 0:
            return None
        return {'status': state['status'], 'selection': ref, 'retry_in': round(remaining, 1)}

    def candidates():
        """Each production backend in order (the pick first): whether it can serve now, and its lane's quiet time."""
        out = []
        for ref in (selection.candidates() if selection is not None else []):
            entry = {'ref': ref}
            try:
                sel = selection.resolve(ref)
            except SelectionRejected as exc:
                out.append({**entry, 'servable': False, 'reason': str(exc)})
                continue
            lane, need = lane_for(sel)
            sample = getattr(lane, 'last_sample', None) or {}
            ready = sample.get('ready', True) if isinstance(lane, SharedModelMonitor) else True
            out.append({**entry, 'ref': sel['ref'], 'servable': True, 'ready': bool(ready), 'rejecting': backend_rejecting(sel),
                        'quiet_seconds': round(lane.quiet_for(), 1), 'required_quiet': need})
        return out

    def call_window():
        """The longest one call can occupy the gate: admission hold plus the response wait."""
        return float(gcfg['hold_seconds']) + min(RESPONSE_CAP_SECONDS, max(1, float(gcfg.get('request_timeout_seconds', 120))))

    def client_deadline_after(started, job_id, grant_id):
        """Monotonic time by which this job call's caller has given up, if its limit is configured and known."""
        limit = gcfg.get('client_timeout_seconds')
        if not limit or job_ledger is None or not job_id:
            return None
        try:
            call = next((c for c in job_ledger.get(job_id)['call_records'] if c['reservation_id'] == grant_id), None)
        except (ValueError, KeyError):
            return None
        if call is None:
            return None
        return started + (float(call['created']) + float(limit) - CLIENT_DEADLINE_MARGIN - time.time())

    def required_quiet(sel):
        """The idle time a call to the active selection waits for: a local model's own window, else the gate's."""
        lane, need = lane_for(sel)
        return lane.quiet_for(), need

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
                try:
                    model = selection.current()['model'] if selection is not None else gcfg['model']
                except SelectionRejected as exc:
                    return self.reply(503, {'error': 'memory_model_not_selectable', 'reason': str(exc)})
                return self.reply(200, {'object': 'list', 'data': [{'id': model, 'object': 'model'}]})
            if self.path == '/internal/status':
                job_status=job_ledger.summary() if job_ledger is not None else {'mode':'component_jobless'}
                # The pick, resolved once: whether it can be served at all (a delivery waits instead of spending attempts).
                sel, rejected = current()
                quiet, need = required_quiet(sel)
                return self.reply(200, {'quiet_seconds': round(quiet, 1), 'required_quiet': need,
                                        'backend_rejecting': backend_rejecting(sel), 'selection_rejected': rejected,
                                        'candidates': candidates(),
                                        'call_window_seconds': call_window(),
                                        'budget_remaining': ledger.remaining(), 'requests_remaining': ledger.requests_remaining(), 'sample': monitor.last_sample,
                                        'identity_changes': monitor.identity_changes, 'user_collisions': monitor.collisions,
                                        'job_budgets':job_status, 'selection':selection.published if selection is not None else None, **stats})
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
                body = value.get('payload') if reserving else value
                g, backend_secret, wire_options, selected = gcfg, backend_key, CLOUD_WIRE_OPTIONS, None
                active_selection=selection
                lookup_id=value.get('job_id') if reserving else job_id
                if job_ledger is not None and lookup_id:
                    from .remote_selection import for_job
                    active_selection=for_job(selection,job_ledger,lookup_id)
                if active_selection is not None:
                    selected = active_selection.current() if reserving else active_selection.for_payload(body)
                    g, backend_secret, wire_options = active_selection.gate_config(gcfg, selected), selected.get('key'), selected.get('wire', {})
                retain_job = False
                temperature = 0
                if job_ledger is not None and lookup_id:
                    try:
                        job_record = job_ledger.get(lookup_id)
                        retain_job = job_record['kind'] == 'retain'
                        if retain_job:
                            temperature = retry_temperature(job_record['spec'].get('attempt') or 1)
                    except (KeyError, ValueError):
                        pass  # Existing durable-job admission remains authoritative.
                raw, cap, reserved_tokens = prepare_selected_payload(body, g, selected,
                    retain_job=retain_job, reserving=reserving, temperature=temperature)
                routed_request = None
                if not reserving and selected is not None and selected['kind'] == OPENCODE_KIND:
                    # Built (registration read) before any reservation: an unreachable OpenCode costs nothing.
                    # A stable session per memory job: gateways route and cache by it.
                    try:
                        routed_request = opencode_request(active_selection, selected, json.loads(raw), routed_session(job_id))
                    except (KeyError, TypeError):
                        raise ValueError('invalid_tool_call_shape')
                    except (OSError, ValueError):
                        stats['backend_errors'] += 1
                        return self.reply(503, {'error': 'opencode_unavailable'})
            except SelectionRejected as exc:
                stats['rejected_selection'] = stats.get('rejected_selection', 0) + 1
                return self.reply(503, {'error': 'memory_model_not_selectable', 'reason': str(exc)})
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
            kind = selected['kind'] if selected is not None else ('direct' if is_cloud(gcfg) else LOCAL_KIND)
            lane, lane_quiet = lane_for(selected)
            job_deadline=None
            if job_ledger is not None:
                try:
                    job_deadline=json.loads(job_ledger.checkpoint(job_id)['spec'])['limits']['deadline']
                    deadline=min(deadline,started+max(0,job_deadline-time.time()))
                except JobStopped as exc:
                    return self.reply(429,{'error':exc.reason,'job_status':exc.status})
                except (ValueError,KeyError,TypeError):
                    return self.reply(403,{'error':'job_identity_rejected'})
            client_deadline = client_deadline_after(started, job_id, grant_id)
            if client_deadline is not None:
                deadline = min(deadline, client_deadline)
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
                    if lane.admit(lane_quiet if lane is not monitor else float(g['quiet_seconds'])):
                        admitted = True
                        break
                    if time.monotonic() >= deadline:
                        stats['rejected_busy'] += 1
                        return self.reply(503, {'error': 'shared_model_busy_or_identity_unknown'})
                    time.sleep(min(0.25, max(0, deadline - time.monotonic())))
                if client_deadline is not None and client_deadline - time.monotonic() < 1:
                    stats['client_gone'] = stats.get('client_gone', 0) + 1
                    return self.reply(503, {'error': 'client_deadline_passed'})
                ident = ledger.reserve(reserved_tokens)  # durable BEFORE network dispatch
                if ident is None:
                    stats['rejected_budget'] += 1
                    return self.reply(429, {'error': 'daily_memory_token_budget_exhausted'})
                if job_ledger is not None:
                    job_deadline=job_ledger.authorize_dispatch(job_id,grant_id,payload_hash(json.loads(raw)),
                        prompt_tokens=reserved_tokens-cap,completion_cap=cap)
                    job_dispatched=True
                cloud, routed = kind == 'direct', kind == OPENCODE_KIND
                event.update(status='unknown', request_bytes=len(raw), max_tokens=cap,
                             prompt_tokens=reserved_tokens-cap, model=g['model'],
                             endpoint_type=('cloud-openai-https' if cloud else 'opencode-generate-chat' if routed
                                            else 'local-openai-compatible-direct'),
                             tokenizer_identity=(g.get('tokenizer') or {}).get('identity') or ('weighted-estimate-floor-%s' % VALIDATED_FLOOR if routed else None))
                if selected is not None:event['selection'] = selected['ref']
                if job_ledger is not None:event.update(job_id=job_id,job_reservation_id=grant_id)
                if routed:
                    request = routed_request
                else:
                    headers = {'Content-Type': 'application/json', **(selected or {}).get('headers', {})}
                    if cloud:headers['Authorization'] = 'Bearer ' + backend_secret
                    wire = raw
                    if cloud:
                        # Provider-only knobs go on the wire, never into the normalized payload a
                        # job grant returns (Hindsight forwards that payload as SDK arguments).
                        wire = json.dumps({**json.loads(raw), **wire_options}, ensure_ascii=False).encode()
                    request = urllib.request.Request(g['backend'] + ('/chat/completions' if cloud else '/v1/chat/completions'),
                                                     data=wire, headers=headers, method='POST')
                dispatched_at = time.monotonic()
                event['admission_ms'] = round((dispatched_at - started) * 1000, 1)
                response_budget = min(RESPONSE_CAP_SECONDS, max(1, float(gcfg.get('request_timeout_seconds', 120))))
                if job_deadline is not None:
                    response_budget=min(response_budget,max(0.001,job_deadline-time.time()))
                if client_deadline is not None:
                    response_budget = min(response_budget, max(0.001, client_deadline - time.monotonic()))
                response_deadline = time.monotonic() + response_budget
                catalog_deadline = min(response_deadline, time.monotonic() + CATALOG_LOAD_SECONDS)
                while True:
                    try:
                        with urllib.request.urlopen(request, timeout=max(0.001, response_deadline - time.monotonic())) as response:
                            body = _read_limited(response, MAX_RESPONSE_BYTES, response_deadline)
                        break
                    except urllib.error.HTTPError as exc:
                        # No provider request was made, so sending the same call again spends nothing.
                        if not (routed and catalog_not_loaded(exc, selected)) or time.monotonic() + 0.25 >= catalog_deadline:
                            raise
                        time.sleep(0.25)
                event.update(response_ms=round((time.monotonic() - dispatched_at) * 1000, 1), response_bytes=len(body))
                if len(body) > MAX_RESPONSE_BYTES: raise ValueError('backend_response_limit')
                decoded = (opencode_completion(body, selected, json_requested=bool(json.loads(raw).get('response_format')))
                           if routed else json.loads(body))
                if routed:
                    # The gate's own record only (the answer keeps the chat-completions usage shape).
                    reasoning = ((json.loads(body).get('data') or {}).get('usage') or {}).get('reasoningTokens')
                    if isinstance(reasoning, int):
                        event['reasoning_tokens'] = reasoning
                routed_controls = decoded.pop('generation_controls', None) if routed else None
                if routed and decoded.pop('content_normalized', None):
                    event['content_normalized'] = 'markdown_json_fence'
                if routed:body = json.dumps(decoded, ensure_ascii=False).encode()
                observed = (decoded.get('usage') or {}).get('total_tokens') if isinstance(decoded, dict) and isinstance(decoded.get('usage'), dict) else None
                if isinstance(observed, int) and not isinstance(observed, bool) and observed >= 0:
                    event['observed_total_tokens'] = observed
                if cloud and decoded.get('model') != g['model']:raise ValueError('cloud_response_model_mismatch')
                # Only the local backend's chat template is reproduced exactly; hosted and routed prompt
                # counts are verified against the cap.
                exact = kind == LOCAL_KIND
                # 2026-10-21: antigravity via the agy bridge answered with 35-66K output tokens against a 27 776 cap
                # (it cannot enforce max_tokens and continues on its own); each answer was discarded as unverified.
                # An explicit "maxTokens not_enforced" (core .28 advisory controls) allows the overrun; an explicit
                # "enforced" keeps the cap strict; without either (an older core, a model declaring no controls) the
                # routed provider's own reported usage is accepted as before.
                controls = routed_controls
                event['generation_controls'] = controls
                overrun_allowed = routed and (not isinstance(controls, dict) or controls.get('maxTokens') == 'not_enforced')
                tokens = verified_usage(decoded, cap, reserved_tokens, reserved_tokens-cap if exact else None,
                                        overrun_allowed=overrun_allowed)
                overrun = max(0, decoded['usage']['completion_tokens'] - cap)
                if overrun:
                    event['output_overrun_tokens'] = overrun
                    stats['output_overruns'] = stats.get('output_overruns', 0) + 1
                if job_ledger is not None:
                    job_ledger.settle(job_id,grant_id,decoded['usage']['prompt_tokens'],decoded['usage']['completion_tokens'],
                                      prompt_exact=exact, overrun=bool(overrun))
                    job_dispatched=False
                event.update(status='completed', usage=decoded['usage'],
                             finish=[c.get('finish_reason') for c in decoded['choices']],
                             duration_ms=round((time.monotonic() - started) * 1000, 1))
                if retain_job:
                    # Before the record is written, so the record says what the caller was given.
                    conformed, report = conform_completion(body, value.get('response_format'))
                    if report:
                        body = conformed
                        event['conformed'] = report
                        stats['answers_conformed'] = stats.get('answers_conformed', 0) + 1
                truncated = 'length' in event['finish']
                event['output_status'] = 'truncated' if truncated else 'returned'
                stats['last_output_status'] = event['output_status']
                ledger.settle(ident, event, tokens)
                ident = None
                stats['completed'] += 1
                stats['last_completed_at'] = time.time()
                if truncated:
                    stats['truncated_outputs'] = stats.get('truncated_outputs', 0) + 1
                if selected is not None:
                    active_selection.report(selected, 'memory_model_output_truncated' if truncated else None)
                rejecting.pop((selected or {}).get('ref') or g['model'], None)
                return self.reply(200, body)
            except JobStopped as exc:
                event.update(status='job_stopped',job_status=exc.status,reason=exc.reason)
                return self.reply(429,{'error':exc.reason,'job_status':exc.status})
            except urllib.error.HTTPError as exc:
                event.update(status='backend_error', http_status=exc.code)
                if 'dispatched_at' in locals():
                    event['response_ms'] = round((time.monotonic() - dispatched_at) * 1000, 1)
                stats['last_output_status'] = 'unknown'
                stats['backend_errors'] += 1
                # OpenCode's typed failure (core .28) decides when present: "none" only on evidence that nothing was
                # generated, "unknown" stays unknown whatever the status. Without one the status rules apply as before.
                failure = typed_failure(exc) if kind == OPENCODE_KIND else None
                if failure:
                    event['failure'] = failure
                if failure and failure.get('reason') == STRUCTURED_RESULT_MISSING and ident is not None:
                    # The call is over and no answer reached anyone: no second generation can race it, and nothing can have
                    # been stored from it. Its usage is not reported, so the whole reservation stays charged. The backend
                    # works; only this answer was unusable, so it is held off for nothing and the retain's next attempt differs.
                    event.update(status='answer_unusable', duration_ms=round((time.monotonic() - started) * 1000, 1))
                    ledger.settle(ident, event, reserved_tokens)
                    ident = None
                    stats['answers_unusable'] = stats.get('answers_unusable', 0) + 1
                    if job_dispatched:
                        try:
                            job_ledger.settle(job_id, grant_id, reserved_tokens - cap, cap, prompt_exact=False)
                            job_dispatched = False
                        except (ValueError, JobStopped):
                            pass
                    return self.reply(502, {'error': 'model_answer_unusable', 'reason': STRUCTURED_RESULT_MISSING})
                definite = failure['generation'] == 'none' if failure else exc.code in DEFINITE_REJECTIONS
                backend_wide = (failure['category'] != 'invalid_request') if failure else exc.code in BACKEND_REJECTIONS
                if definite and ident is not None:
                    # The provider refused the request: nothing was generated. Release its reservation and settle the
                    # job's call at zero so the job ends FAILED (retryable), never AMBIGUOUS.
                    event.update(status='backend_rejected', duration_ms=round((time.monotonic() - started) * 1000, 1))
                    ledger.settle(ident, event, 0, rejected=True)
                    ident = None
                    if job_dispatched:
                        try:
                            job_ledger.settle(job_id, grant_id, 0, 0, prompt_exact=False,
                                              provider_rejected=exc.code if backend_wide else None)
                            job_dispatched = False
                        except (ValueError, JobStopped):
                            pass
                    stats['backend_rejected'] = stats.get('backend_rejected', 0) + 1
                # Backend-wide refusals, and a backend answering 5xx (2026-10-21: the agy gateway refused three retains in
                # 35 s for host memory, each relayed by OpenCode as a 503), hold callers off until the next success. A 5xx
                # stays an unknown outcome above: it does not prove that nothing was generated.
                if (definite and backend_wide) or (not definite and exc.code in BACKEND_REJECTIONS) or exc.code >= 500:
                    retry_ms = (failure or {}).get('retryAfterMs')
                    hold((selected or {}).get('ref') or g['model'], exc.code,
                         retry_ms / 1000 if isinstance(retry_ms, (int, float)) else None)
                if selected is not None:active_selection.report(selected, backend_failure(exc, selected['kind'] == OPENCODE_KIND))
                return self.reply(502, {'error': 'backend_http_error', 'status': exc.code})
            except Exception as exc:
                event.update(status='unknown', error=type(exc).__name__, detail=str(exc)[:120])
                stats['last_output_status'] = 'unknown'
                stats['backend_errors'] += 1
                # 2026-10-21: a backend that did not answer within the call timeout (Gemini thinking 32-44K tokens, first
                # text after ~250 s) got every retry again and the next backend in order was never tried. A timeout
                # stays an unknown outcome (something may have been generated) and holds the backend off like a 5xx.
                if isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError):
                    hold((selected or {}).get('ref') or g['model'], 'timeout')
                if selected is not None:active_selection.report(selected, 'memory_model_call_unverified:' + type(exc).__name__)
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
                    if admitted: lane.finish()
                    single.release()
    return H


def serve(cfg):
    from . import config as C
    g = cfg['llm_gate']
    require_model_config(g)
    if C.state_path(cfg, 'qualification-hard-stop').exists():
        raise SystemExit('candidate qualification hard stop; use a fresh reviewed attempt')
    key = C.secret(cfg, g['token_file'])
    backend_key = C.secret(cfg, g['credential_file']) if is_cloud(g) else None
    if is_cloud(g) and not backend_key:raise SystemExit('cloud backend credential required')
    selection = load_selection(cfg, g)
    monitor_model = None
    if selection is not None:
        try:
            monitor_model = selection.default['model']
        except SelectionRejected:
            monitor_model = selection.default_ref  # routed default whose catalog is not readable yet
    monitor_config = {**g, 'model': monitor_model} if selection is not None else g
    monitor = (CloudLaneMonitor(monitor_config) if is_cloud(g) or g.get('backend_kind') == ROUTED_BASE
               else SharedModelMonitor(monitor_config))
    stop = threading.Event()
    threading.Thread(target=monitor.run, args=(stop,), daemon=True).start()
    local_monitor = None
    if selection is not None:
        local = [c for c in selection.choices.values() if c.get('kind') == LOCAL_KIND]
        if len(local) > 1:raise SystemExit('one local memory model at most')
        if local:
            # The local Qwen is shared with the user's own sessions: admit only after its gateway is quiet.
            local_monitor = SharedModelMonitor({**g, **local[0]})
            threading.Thread(target=local_monitor.run, args=(stop,), daemon=True).start()
        try:selection.current()  # publish what is selectable before the first request
        except SelectionRejected:pass
    # A routed provider served by the user's own local engine (route "shared"): its calls pass through the engine's
    # gateway and wait for the user's traffic to be quiet, like a local choice.
    shared_lanes = {}
    for provider, route in ((selection.routes if selection is not None else {}) or {}).items():
        if isinstance(route.get('shared'), dict):
            shared_lanes[provider] = SharedModelMonitor({**g, **route['shared'], 'via_gateway': True})
            threading.Thread(target=shared_lanes[provider].run, args=(stop,), daemon=True).start()
    ledger = Ledger(C.state_path(cfg, 'llm-gate-ledger.jsonl'), g['daily_token_budget'], g.get('max_requests'), g.get('unknown_hold_days', 2))
    jobs=None
    if g.get('require_jobs'):
        from .job_budget import JobLedger
        jobs=JobLedger(g['job_ledger_path'],allowed_root=g['job_ledger_root'])
    stats = {'completed': 0, 'rejected_busy': 0, 'rejected_budget': 0, 'rejected_concurrency': 0, 'backend_errors': 0}
    server = None
    for attempt in range(120):
        try:
            server = ThreadingHTTPServer((g['listen_host'], g['listen_port']), make_handler(g, key, monitor, ledger, stats,jobs,backend_key,selection,local_monitor,shared_lanes))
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
