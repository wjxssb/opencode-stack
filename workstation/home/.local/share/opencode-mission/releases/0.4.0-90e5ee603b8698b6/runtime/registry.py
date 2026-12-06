"""The registry: which capability can run now, on which device, and one way to submit, follow, cancel and settle a job
whatever adapter does it. It is a router, not a store: a job id is `<adapter>:<the producer's own job>`, so status,
cancel and result go straight to the producer's record; the only files written here are receipts (one per settled job)
and the list of verified runs that lets a capability be called AVAILABLE.

  workers.json  {"schema": "opencode.workers/1", "devices": path, "verified": path, "state_root": path, "allow_paid": false,
                 "adapters": [{"id", "module": dotted name or file.py, "class", "args": {...}, "enabled": true}]}

An adapter that fails to load or to discover is reported UNHEALTHY with its error; the others go on working (the
user, 2026-11-09: "不能因为一个 MCP 不可用就导致整个 Core 状态失效").
"""
import hashlib
import importlib
import importlib.util
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

from .contract import (AVAILABLE, ENDED, RECEIPT_SCHEMA, RESOURCE_BLOCKED, UNCONFIGURED, UNHEALTHY, UNSUPPORTED, UNVERIFIED, USABLE, VERSION, Adapter,
                       WorkerError, now, retry_key, sha256_file, write_durable)

CONFIG_SCHEMA = 'opencode.workers/1'
VERIFIED_SCHEMA = 'opencode.workers.verified/1'
ORDER = {AVAILABLE: 0, UNVERIFIED: 1, RESOURCE_BLOCKED: 2, UNHEALTHY: 3, UNCONFIGURED: 4, UNSUPPORTED: 5}
REFUSAL = {UNCONFIGURED: 'BACKEND_UNAVAILABLE', UNHEALTHY: 'BACKEND_UNAVAILABLE', UNSUPPORTED: 'UNSUPPORTED_TASK'}


class Registry:
    def __init__(self, config, base=None):
        if not isinstance(config, dict):
            base = base or Path(config).resolve().parent
            config = json.loads(Path(config).read_text())
        if config.get('schema') != CONFIG_SCHEMA:
            raise ValueError(f'worker config schema is {config.get("schema")!r}, expected {CONFIG_SCHEMA}')
        self.base = Path(base or '.').resolve()
        self.config = config
        self.state_root = self.path(config.get('state_root') or 'runtime-state')
        self.verified_path = self.path(config.get('verified') or str(self.state_root / 'verified.json'))
        self.allow_paid = bool(config.get('allow_paid'))
        self.adapters, self.entries = {}, []
        self._found = {}
        for spec in config.get('adapters', []):
            entry = {'id': spec['id'], 'enabled': spec.get('enabled', True), 'module': spec.get('module'), 'class': spec.get('class'), 'error': None}
            self.entries.append(entry)
            try:
                cls = self.load(spec['module'], spec.get('class', 'ADAPTER'))
                adapter = cls(spec['id'], self.expand(spec.get('args') or {}), self)
                if not isinstance(adapter, Adapter):
                    raise TypeError(f'{spec["class"]} is not a runtime Adapter')
                self.adapters[spec['id']] = adapter
                entry.update(kind=adapter.kind, transport=adapter.transport, version=adapter.version, mock=bool(adapter.mock))
            except Exception as e:  # one adapter that cannot load is that adapter's fault alone
                entry['error'] = f'{type(e).__name__}: {e}'

    # ---- configuration ------------------------------------------------------------------------------------------------
    def path(self, p):
        """A path named by the config itself (state_root, verified, devices): `${base}` and `~` as in an adapter's arguments,
        relative to the config's directory, and without `..` left in it (a path written into a receipt is read by others)."""
        p = Path(self.expand(str(p)))
        return Path(os.path.normpath(p if p.is_absolute() else self.base / p))

    def expand(self, value):
        """`${base}` in an adapter's arguments is the directory of the config file: a config moves with its tree."""
        if isinstance(value, str):
            return os.path.expanduser(value.replace('${base}', str(self.base)))
        if isinstance(value, list):
            return [self.expand(v) for v in value]
        if isinstance(value, dict):
            return {k: self.expand(v) for k, v in value.items()}
        return value

    def load(self, module, name):
        if module.endswith('.py'):
            file = self.path(module)
            spec = importlib.util.spec_from_file_location('runtime_adapter_' + hashlib.sha256(str(file).encode()).hexdigest()[:12], file)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
        else:
            mod = importlib.import_module(module)
        return getattr(mod, name)

    def devices(self):
        """The device registry, read each time: a GPU added to the file is known to the next call."""
        p = self.config.get('devices')
        if not p:
            return {}
        try:
            doc = json.loads(self.path(p).read_text())
        except (OSError, ValueError) as e:
            return {'error': f'{type(e).__name__}: {e}'}
        return {'by_uuid': {d['uuid']: d for d in doc.get('devices', [])}, 'cpu': doc.get('cpu_workers', {})}

    # ---- what can run now -----------------------------------------------------------------------------------------------
    def found(self, id, fresh=False):
        """What an adapter measures of its backends, kept for a few seconds so one request does not measure twice."""
        held = self._found.get(id)
        if held and not fresh and time.time() - held[0] < 5:
            return held[1]
        try:
            value = self.adapters[id].discover()
        except Exception as e:
            value = {'error': f'{type(e).__name__}: {e}'}
        self._found[id] = (time.time(), value)
        return value

    def device_policy(self, row, devices):
        """None, or why the device policy forbids this row: a reserved device, a device kept for another kind of work, a
        device nobody registered."""
        device = row.get('device') or {}
        uuid = device.get('uuid')
        if not uuid:
            return None                       # CPU work or an external service: no local GPU to protect
        if 'error' in devices:
            return f'the device registry cannot be read ({devices["error"]})'
        d = devices.get('by_uuid', {}).get(uuid)
        if d is None:
            return f'device {uuid} is not in the device registry'
        if d.get('reserved') and d.get('role') != row['media']:
            return f'device {uuid} ({d.get("name")}) is reserved for {d.get("role")}: {d.get("owner")}'
        if d.get('role') != row['media']:
            return f'device {uuid} ({d.get("name")}) is kept for {d.get("role")} work; the device registry gives {row["media"]} no device'
        return None

    def judge(self, entry, adapter, row, health, devices, verified):
        """The state of one row, and every blocker that applies (the state is the first one in this order)."""
        blockers = []

        def block(state, detail, why):
            blockers.append({'state': state, 'detail': detail, 'reason': why})

        if not entry['enabled']:
            block(RESOURCE_BLOCKED, 'POLICY', 'the adapter is disabled in the worker config')
        if not row['supported']:
            block(UNSUPPORTED, 'BACKEND_CANNOT', row.get('reason') or 'the backend cannot do this')
        if not row['configured']:
            block(UNCONFIGURED, 'ADAPTER_ONLY', row.get('reason') or 'no backend is configured: the adapter exists, nothing can run')
        elif not row['installed']:
            block(UNCONFIGURED, 'BACKEND_MISSING', row.get('reason') or 'the backend is configured but its model or service is not installed')
        if row['cost'] == 'paid' and not self.allow_paid:
            block(RESOURCE_BLOCKED, 'POLICY', 'a paid service: not allowed (allow_paid is false in the worker config)')
        policy = self.device_policy(row, devices)
        if policy:
            block(RESOURCE_BLOCKED, 'POLICY', policy)
        h = (health.get('by_backend') or {}).get(row.get('backend'), health)
        if row['configured'] and row['installed'] and not h.get('ok', False):
            if h.get('resource'):
                block(RESOURCE_BLOCKED, 'INSUFFICIENT', h.get('reason') or 'not enough resources now')
            else:
                block(UNHEALTHY, 'NOT_ANSWERING', h.get('reason') or 'the backend does not answer')
        if blockers:
            first = blockers[0]
            return first['state'], first['detail'], first['reason'], blockers
        if adapter.mock:
            return UNVERIFIED, 'MOCK', 'a mock adapter for the runtime\'s own tests: not inference, never AVAILABLE', []
        if row['fixture']:
            return UNVERIFIED, 'FIXTURE', 'a fixture backend: not a model, never AVAILABLE', []
        evidence = verified.get((row['capability'], entry['id'], (row.get('model') or {}).get('identity'), adapter.version))
        if evidence:
            return AVAILABLE, 'VERIFIED', f'verified by {evidence["receipt"]}', []
        return UNVERIFIED, 'NO_VERIFIED_RUN', 'installed and reachable; no verified run of this model through this adapter version is on record', []

    def capabilities(self, only=None, fresh=False):
        """{'adapters': [...], 'capabilities': [...]}: every row with its state now. `only`: a capability name, to measure
        just the adapters that may offer it."""
        devices, verified = self.devices(), self.verified()
        adapters, rows = [], []
        for entry in self.entries:
            a = {k: entry.get(k) for k in ('id', 'kind', 'transport', 'version', 'mock', 'enabled')}
            adapter = self.adapters.get(entry['id'])
            if adapter is None:
                adapters.append({**a, 'state': UNHEALTHY, 'error': entry['error']})
                continue
            if only and not any(only.startswith(p) for p in getattr(adapter, 'offers', ('',))):
                continue
            if not entry['enabled']:
                adapters.append({**a, 'state': RESOURCE_BLOCKED, 'error': 'disabled in the worker config'})
                continue
            found = self.found(entry['id'], fresh)
            try:
                listed = adapter.capabilities(found)
                health = adapter.health(found) or {}
            except Exception as e:
                adapters.append({**a, 'state': UNHEALTHY, 'error': f'{type(e).__name__}: {e}', 'discover_error': found.get('error')})
                continue
            adapters.append({**a, 'state': 'LOADED', 'health': health, **({'discover_error': found['error']} if found.get('error') else {})})
            for row in listed:
                state, detail, reason, blockers = self.judge(entry, adapter, row, health, devices, verified)
                rows.append({**row, 'adapter': entry['id'], 'adapter_version': adapter.version, 'kind': adapter.kind, 'transport': adapter.transport,
                             'mock': bool(adapter.mock), 'state': state, 'detail': detail, 'reason': reason, 'blockers': blockers})
        # a capability that needs another one is no better than what it needs
        by_name = {}
        for r in rows:
            by_name.setdefault(r['capability'], []).append(r)
        for r in rows:
            for need in r['requires']:
                best = min((x for x in by_name.get(need, []) if x['mock'] == r['mock'] or not x['mock']), key=lambda x: ORDER[x['state']], default=None)
                if r['state'] in USABLE and (best is None or best['state'] not in USABLE):
                    why = f'needs {need}, which is {best["state"] + " (" + str(best["reason"]) + ")" if best else "offered by no adapter"}'
                    r.update(state=best['state'] if best else UNCONFIGURED, detail='REQUIRES', reason=why,
                             blockers=[{'state': best['state'] if best else UNCONFIGURED, 'detail': 'REQUIRES', 'reason': why}])
        return {'runtime': VERSION, 'adapters': adapters, 'capabilities': rows}

    def choose(self, capability, adapter=None, backend=None, allow_mock=False, allow_fixture=False):
        """The row a job would go to, or a WorkerError that says why nothing can take it. Nothing is started here."""
        rows = [r for r in self.capabilities(only=capability)['capabilities'] if r['capability'] == capability
                and (adapter is None or r['adapter'] == adapter) and (backend is None or r['backend'] == backend)]
        if not rows:
            raise WorkerError('NO_SUCH_CAPABILITY', f'no adapter offers {capability}' + (f' (adapter {adapter})' if adapter else ''))
        usable = [r for r in rows if r['state'] in USABLE and (allow_mock or not r['mock']) and (allow_fixture or not r['fixture'])]
        if usable:
            return min(usable, key=lambda r: (ORDER[r['state']], r['mock'], r['fixture']))
        best = min(rows, key=lambda r: ORDER[r['state']])
        states = [{'adapter': r['adapter'], 'backend': r['backend'], 'state': r['state'], 'detail': r['detail'], 'reason': r['reason']} for r in rows]
        if best['state'] in USABLE:   # usable only as a mock or a fixture, and the task did not ask for one
            what = 'a mock adapter' if best['mock'] else 'a fixture backend'
            raise WorkerError('BACKEND_UNAVAILABLE', f'{capability} is offered only by {what}; a real task is not sent there', rows=states)
        # the refusal speaks for the nearest row this task could have gone to: a mock or a fixture that is down is not
        # why a real task cannot run (every row is still listed in `rows`)
        best = min([r for r in rows if (allow_mock or not r['mock']) and (allow_fixture or not r['fixture'])] or rows, key=lambda r: ORDER[r['state']])
        if best['state'] == RESOURCE_BLOCKED:
            code = 'RESOURCE_UNAVAILABLE' if best['detail'] == 'INSUFFICIENT' else ('PAID_REFUSED' if best['cost'] == 'paid' and best['reason'].startswith('a paid') else 'POLICY_REFUSED')
        else:
            code = REFUSAL[best['state']]
        raise WorkerError(code, f'{capability} cannot run: {best["state"]}/{best["detail"]}: {best["reason"]}', rows=states)

    def route(self, ways, allow_mock=False, allow_fixture=False):
        """The first of several ways to do one thing that can run now: `ways` are capabilities, or {capability, adapter,
        backend}, in the caller's order of preference. Says which was taken and why each one before it was not; when
        none can run, the refusal is the first way's (the preferred one) and carries them all. Nothing is started."""
        tried = []
        for n, way in enumerate(ways):
            way = {'capability': way} if isinstance(way, str) else way
            named = {k: way[k] for k in ('capability', 'adapter', 'backend') if way.get(k)}
            try:
                row = self.choose(way['capability'], adapter=way.get('adapter'), backend=way.get('backend'), allow_mock=allow_mock, allow_fixture=allow_fixture)
            except WorkerError as e:
                tried.append({**named, 'usable': False, 'code': e.code, 'reason': e.message})
                continue
            tried.append({**named, 'usable': True, 'state': row['state'], 'detail': row['detail']})
            return {'chosen': n, 'capability': way['capability'], 'adapter': row['adapter'], 'backend': row['backend'],
                    'availability': {'state': row['state'], 'detail': row['detail']}, 'tried': tried}
        if not tried:
            raise WorkerError('INVALID_INPUT', 'no way was named')
        raise WorkerError(tried[0]['code'], 'none of these can run: ' + '; '.join(f'{t["capability"]}: {t["reason"]}' for t in tried)[:1500], tried=tried)

    def attempt_key(self, key, adapter=None, limit=8):
        """The key under which the work named `key` starts or goes on: the first of key, key/retry-1 ... whose job is not
        on record as FAILED or CANCELLED. A job still running, or one that succeeded, keeps its key (it is waited for,
        or answered again); a series that failed `limit` times over is not started again."""
        for n in range(limit + 1):
            k = retry_key(key, n)
            jobs = [j for j in self.recover(k, adapter) if j.get('job')]
            if not jobs or any(j.get('state') not in ('FAILED', 'CANCELLED') for j in jobs):
                return {'key': k, 'attempt': n, 'jobs': jobs}
        raise WorkerError('WORKER_FAILED', f'{key} failed or was cancelled {limit + 1} times; it is not started again')

    # ---- one job --------------------------------------------------------------------------------------------------------
    def split(self, job):
        id, _, native = str(job).partition(':')
        if id not in self.adapters or not native:
            raise WorkerError('NO_SUCH_JOB', f'no adapter for job {job!r}')
        return self.adapters[id], native

    def estimate(self, capability, task, **where):
        row = self.choose(capability, **where)
        adapter = self.adapters[row['adapter']]
        need = adapter.estimate_resources(capability, task, self.found(row['adapter']))
        return {'capability': capability, 'adapter': row['adapter'], 'backend': row['backend'], 'device': row['device'], 'needs': need,
                'fits': self.fits(row, need)}

    def fits(self, row, need):
        """None when the job fits its device's budget, else why not."""
        uuid = (row.get('device') or {}).get('uuid')
        d = self.devices().get('by_uuid', {}).get(uuid) if uuid else None
        budget = (d or {}).get('budget_mib') or (d or {}).get('memory_mib')
        if budget and need.get('vram_mib') and need['vram_mib'] > budget:
            return f'needs {need["vram_mib"]} MiB of GPU memory; the budget of {uuid} is {budget} MiB'
        return None

    def submit(self, capability, task, key, **where):
        """Start a job. Refused with nothing started when the capability cannot run, the task is invalid or it does not
        fit; the same key and task again answer with the job already started."""
        if not key or not isinstance(key, str):
            raise WorkerError('INVALID_INPUT', 'a job needs an idempotency key')
        row = self.choose(capability, **where)
        adapter, found = self.adapters[row['adapter']], self.found(row['adapter'])
        problems = adapter.validate(capability, task, found)
        if problems:
            raise WorkerError('INVALID_INPUT', '; '.join(str(p) for p in problems)[:1500], problems=problems)
        misfit = self.fits(row, adapter.estimate_resources(capability, task, found))
        if misfit:
            raise WorkerError('RESOURCE_UNAVAILABLE', misfit)
        native = adapter.submit(capability, task, key, row)
        if isinstance(native, dict):
            native, replay = native['job'], bool(native.get('replayed'))
        else:
            replay = False
        return {'job': f'{row["adapter"]}:{native}', 'capability': capability, 'adapter': row['adapter'], 'backend': row['backend'], 'key': key,
                'replayed': replay, 'availability': {'state': row['state'], 'detail': row['detail']},
                **({'label': 'MOCK'} if row['mock'] else {'label': 'FIXTURE'} if row['fixture'] else {})}

    def status(self, job):
        adapter, native = self.split(job)
        s = adapter.status(native)
        return {'job': job, **s}

    def cancel(self, job, reason=''):
        adapter, native = self.split(job)
        return {'job': job, **adapter.cancel(native, reason)}

    def recover(self, key, adapter=None):
        """The job a key started, asked of the adapters (their producers' records): [] when none knows it."""
        jobs = []
        for id, a in self.adapters.items():
            if adapter in (None, id):
                try:
                    native = a.recover(key)
                except Exception as e:
                    jobs.append({'adapter': id, 'error': f'{type(e).__name__}: {e}'})
                    continue
                if native:
                    jobs.append({'adapter': id, 'job': f'{id}:{native}', **a.status(native)})
        return jobs

    def result(self, job):
        """The receipt of a settled job, written beside the others. The adapter's answer is checked here, once for all
        adapters: a SUCCEEDED job whose outputs are missing or changed is FAILED / OUTPUT_MISSING."""
        adapter, native = self.split(job)
        r = adapter.result(native)
        if r.get('state') not in ENDED:
            raise WorkerError('WORKER_FAILED', f'{job} is {r.get("state")}: not settled yet', nothing_started=False)
        outputs, missing = [], []
        for o in r.get('outputs') or []:
            p = Path(o['path'])
            if not p.is_file():
                missing.append(f'{o["path"]} does not exist')
                continue
            sha = sha256_file(p)
            if o.get('sha256') and o['sha256'] != sha:
                missing.append(f'{o["path"]} is not the file the worker reported (sha256 {sha[:12]}, reported {o["sha256"][:12]})')
                continue
            outputs.append({**o, 'path': str(p.resolve()), 'sha256': sha, 'bytes': p.stat().st_size})
        state, error = r['state'], r.get('error')
        if state == 'SUCCEEDED' and missing:
            state, error = 'FAILED', {'code': 'OUTPUT_MISSING', 'message': '; '.join(missing)[:1500]}
        if state == 'SUCCEEDED' and r.get('expects_outputs', True) and not outputs:
            state, error = 'FAILED', {'code': 'OUTPUT_MISSING', 'message': 'the worker reported success and no output file'}
        verification = r.get('verification') or {'kind': 'tool_measured', 'state': 'unverifiable', 'checks': []}
        if state != r['state']:
            verification = {'kind': 'tool_measured', 'state': 'mismatch', 'checks': [{'check': 'outputs exist with the reported hash', 'pass': False,
                                                                                       'detail': error['message']}]}
        row = next((c for c in self.capabilities(only=r.get('capability'))['capabilities']
                    if c['capability'] == r.get('capability') and c['adapter'] == adapter.id and c['backend'] == r.get('backend', c['backend'])), {})
        receipt = {'schema': RECEIPT_SCHEMA, 'run': job, 'capability': r.get('capability'),
                   'adapter': {'id': adapter.id, 'version': adapter.version, 'kind': adapter.kind, 'transport': adapter.transport,
                               'mock': bool(adapter.mock), 'fixture': bool(r.get('fixture', row.get('fixture', False)))},
                   'backend': r.get('backend', row.get('backend')), 'model': r.get('model', row.get('model')), 'device': r.get('device', row.get('device')),
                   'state': state, 'error': error, 'key': r.get('key'), 'inputs': r.get('inputs') or [], 'outputs': outputs,
                   'seconds': r.get('seconds'), 'measures': r.get('measures') or {}, 'verification': verification,
                   'producer': r.get('producer'), 'started': r.get('started'), 'finished': r.get('finished') or self.settled_at(job)}
        if adapter.mock:
            receipt['label'] = 'MOCK: produced by a mock adapter, not by a model or a tool'
        elif receipt['adapter']['fixture']:
            receipt['label'] = 'FIXTURE: produced by a fixture backend, not by a model'
        path = self.receipt_path(job)
        write_durable(path, receipt)
        return {**receipt, 'receipt': str(path), 'receipt_sha256': sha256_file(path)}

    def receipt_path(self, job):
        return self.state_root / 'receipts' / (hashlib.sha256(job.encode()).hexdigest()[:24] + '.json')

    def settled_at(self, job):
        """When a job without an end time of its own was first seen settled: a receipt asked for again reads the same."""
        try:
            return json.loads(self.receipt_path(job).read_text())['finished']
        except (OSError, ValueError, KeyError):
            return now()

    def run(self, capability, task, key, timeout=3600, poll_s=1.0, stop=None, on_submit=None, **where):
        """Submit, wait, settle: the receipt. A deadline or `stop` (a threading.Event) cancels the job at its producer and
        the receipt says so; nothing is retried here (retries are the mission's, counted)."""
        stop = stop or threading.Event()
        started = self.submit(capability, task, key, **where)
        job = started['job']
        if on_submit:
            on_submit(started)
        deadline = time.time() + timeout
        while True:
            s = self.status(job)
            if s['state'] in ENDED:
                break
            if stop.is_set() or time.time() > deadline:
                why = 'cancelled by the caller' if stop.is_set() else f'no result within {timeout} s'
                self.cancel(job, why)
                receipt = self.result(job) if self.status(job)['state'] in ENDED else {'run': job, 'state': 'CANCELLED', 'outputs': []}
                if not stop.is_set():
                    receipt = {**receipt, 'state': 'FAILED', 'error': {'code': 'TIMEOUT', 'message': why}}
                return {**receipt, 'availability': started['availability']}
            stop.wait(poll_s)
        return {**self.result(job), 'availability': started['availability'], 'replayed': started['replayed']}

    # ---- verified runs: what lets a row be AVAILABLE --------------------------------------------------------------------------
    def verified(self):
        """{(capability, adapter, model identity, adapter version): entry} for every entry whose receipt still stands: the
        file is there with the recorded hash. An entry for another model identity or adapter version matches nothing, so
        a changed model or adapter is UNVERIFIED until it is run again."""
        try:
            doc = json.loads(self.verified_path.read_text())
        except (OSError, ValueError):
            return {}
        out = {}
        for e in doc.get('entries', []):
            p = Path(e['receipt'])
            if p.is_file() and sha256_file(p) == e['receipt_sha256']:
                out[(e['capability'], e['adapter'], e['identity'], e['adapter_version'])] = e
        return out

    def record_verified(self, receipt_path, note=None):
        """Enter a receipt as evidence. Refused unless it is a real, verified success: not a mock, not a fixture, state
        SUCCEEDED with outputs that are still there, and a verification that passed."""
        p = Path(receipt_path).resolve()
        r = json.loads(p.read_text())
        problems = []
        if r.get('schema') != RECEIPT_SCHEMA:
            problems.append('not a worker receipt')
        if r.get('adapter', {}).get('mock') or r.get('adapter', {}).get('fixture'):
            problems.append('a mock or fixture run is not evidence of inference')
        if r.get('state') != 'SUCCEEDED':
            problems.append(f'state is {r.get("state")}')
        if (r.get('verification') or {}).get('state') != 'consistent':
            problems.append(f'verification is {(r.get("verification") or {}).get("state")}, not consistent')
        for o in r.get('outputs') or []:
            if not Path(o['path']).is_file() or sha256_file(o['path']) != o['sha256']:
                problems.append(f'output {o["path"]} is missing or changed')
        if not r.get('outputs'):
            problems.append('no outputs')
        if not (r.get('model') or {}).get('identity'):
            problems.append('the receipt names no model identity')
        if problems:
            raise WorkerError('INVALID_INPUT', 'not recorded as verified: ' + '; '.join(problems))
        try:
            doc = json.loads(self.verified_path.read_text())
        except (OSError, ValueError):
            doc = {'schema': VERIFIED_SCHEMA, 'entries': []}
        entry = {'capability': r['capability'], 'adapter': r['adapter']['id'], 'identity': r['model']['identity'], 'adapter_version': r['adapter']['version'],
                 'receipt': str(p), 'receipt_sha256': sha256_file(p), 'run': r['run'], 'recorded': now(), **({'note': note} if note else {})}
        same = lambda e: (e['capability'], e['adapter'], e['identity'], e['adapter_version'])  # noqa: E731
        doc['entries'] = [e for e in doc['entries'] if same(e) != same(entry)] + [entry]
        write_durable(self.verified_path, doc)
        return entry


def describe(error):
    """Any exception as the error object of an answer."""
    if isinstance(error, WorkerError):
        return error.as_dict()
    return {'code': 'WORKER_FAILED', 'message': f'{type(error).__name__}: {error}', 'nothing_started': False, 'trace': traceback.format_exc()[-1500:]}
