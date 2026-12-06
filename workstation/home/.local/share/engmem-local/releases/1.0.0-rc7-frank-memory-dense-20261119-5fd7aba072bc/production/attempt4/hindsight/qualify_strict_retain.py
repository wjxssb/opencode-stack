"""Blackbox candidate API/worker/provider/gate; fixture counter/model only.

Run only inside a fresh private container/internal PG network with /job-state
mounted to a new fixture directory. Never reads production accounting or routes
to the real Qwen. Every negative response is charged once and must fail closed.
"""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from unittest.mock import patch

from engmem.job_budget import JobLedger, JobLimits, payload_hash
from engmem.llmgate import Ledger, make_handler

os.umask(0o077)
STATE = Path('/job-state')
RUN = uuid.uuid4().hex[:10]
KEY = 'isolated-strict-retain-fixture'
API = 'http://127.0.0.1:8888'
GATE = 'http://127.0.0.1:8889'
DB = JobLedger(STATE/'jobs.db', allowed_root=STATE)
GLOBAL = Ledger(STATE/'global.jsonl', 1_000_000, 30)
MODE = {'case': 'valid'}
FACT = {'what': 'Fixture native port is 8123.', 'when': '2026-10-09',
        'where': 'isolated test', 'who': 'fixture engineer', 'why': 'qualification',
        'fact_type': 'world', 'entities': []}
REPORT = {'classification': 'ACTUAL_API_WORKER_PROVIDER_GATE_WITH_STUB_MODEL',
          'fixture_counter': '20_TOKENS_NOT_PRODUCTION_NUMERIC_PROOF', 'real_model_calls': 0,
          'started_at': datetime.now(timezone.utc).isoformat(), 'cases': [], 'fixture_calls': []}


def save():
    (STATE/'strict-retain-result.json').write_text(json.dumps(REPORT, indent=2)+'\n')


class Monitor:
    last_sample = {'ready': True, 'busy': False}
    identity_changes = 0
    collisions = 0
    def quiet_for(self): return 100
    def admit(self, *args): return True
    def finish(self): pass


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        REPORT['fixture_calls'].append({'case': MODE['case'], 'max_tokens': body.get('max_tokens'), 'at': time.time()})
        case = MODE['case'];finish = 'stop';content = json.dumps({'facts': [FACT]})
        if case == 'length': finish = 'length'
        elif case == 'unknown_finish': finish = 'unknown'
        elif case == 'partial_fact': content = json.dumps({'facts': [FACT, {'what': 'Malformed second fact.'}]})
        elif case == 'duplicate_facts': content = '{"facts": ['+json.dumps(FACT)+'], "facts": []}'
        elif case == 'fenced_json': content = '```json\n'+content+'\n```'
        elif case == 'repair_json': content = '{"facts": ['+json.dumps(FACT)+',]}'
        elif case == 'entity_coercion': content = json.dumps({'facts': [{**FACT, 'entities': [{'name': 'discard me'}]}]})
        elif case == 'unknown_fact_field': content = json.dumps({'facts': [{**FACT, 'hidden': 'discard me'}]})
        elif case == 'nonfinite_json': content = '{"facts": [], "extra": NaN}'
        value = {'id': 'strict-fixture-'+uuid.uuid4().hex, 'object': 'chat.completion',
                 'created': int(time.time()), 'model': body['model'],
                 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': content}, 'finish_reason': finish}],
                 'usage': {'prompt_tokens': 20, 'completion_tokens': 5, 'total_tokens': 25}}
        raw = json.dumps(value).encode();self.send_response(200)
        self.send_header('Content-Type', 'application/json');self.send_header('Content-Length', str(len(raw)))
        self.end_headers();self.wfile.write(raw);save()


def request(method, path, body=None, job_id=None):
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer '+KEY}
    if job_id: headers['X-Engmem-Job-ID'] = job_id
    request = urllib.request.Request(API+path, method=method, headers=headers,
        data=json.dumps(body).encode() if body is not None else None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response: return response.status, json.load(response)
    except urllib.error.HTTPError as error: return error.code, json.loads(error.read())


def main():
    backend = ThreadingHTTPServer(('127.0.0.1', 8890), Backend)
    config = {'model': 'qwen3.8-flash-next', 'backend': 'http://127.0.0.1:8890',
              'quiet_seconds': 0, 'hold_seconds': 1, 'max_tokens': 3200, 'max_prompt_tokens': 12000,
              'request_timeout_seconds': 5, 'tokenizer': {'identity': 'FIXTURE_COUNTER_NOT_PRODUCTION'}, 'require_jobs': True}
    stats = {name: 0 for name in ('completed', 'rejected_busy', 'rejected_budget', 'rejected_concurrency', 'backend_errors')}
    gate = ThreadingHTTPServer(('127.0.0.1', 8889), make_handler(config, KEY, Monitor(), GLOBAL, stats, DB))
    for server in (backend, gate): threading.Thread(target=server.serve_forever, daemon=True).start()
    counter = patch('engmem.llmgate.NativeCounter.count', return_value=20);counter.start()
    environment = {**os.environ, 'ENGMEM_RETAIN_BUDGET_MODE': 'job-gate-v1', 'ENGMEM_REQUIRE_JOBS': 'true',
        'ENGMEM_JOB_GATE_URL': GATE, 'ENGMEM_JOB_LEDGER_ROOT': '/job-state', 'ENGMEM_JOB_LEDGER_PATH': '/job-state/jobs.db',
        'ENGMEM_JOB_LEASE_SECONDS': '120', 'HINDSIGHT_API_LLM_BASE_URL': GATE+'/v1',
        'HINDSIGHT_API_TENANT_API_KEY': KEY, 'HINDSIGHT_API_LLM_API_KEY': KEY,
        'HINDSIGHT_API_DATABASE_SCHEMA': 'strict_'+RUN, 'HINDSIGHT_API_WORKER_ID': 'strict-'+RUN,
        'HINDSIGHT_API_WORKER_POLL_INTERVAL_MS': '100', 'HINDSIGHT_API_LLM_TIMEOUT': '20',
        'HINDSIGHT_API_LLM_CONNECT_TIMEOUT': '2'}
    log = (STATE/'api.log').open('ab')
    process = subprocess.Popen(['/candidate/venv/bin/hindsight-api', '--host', '127.0.0.1', '--port', '8888', '--log-level', 'warning'],
        env=environment, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic()+120
        while time.monotonic()<deadline:
            if process.poll() is not None: raise RuntimeError('strict_fixture_api_start_failed')
            try:
                if request('GET', '/health')[0] == 200: break
            except (OSError, ValueError): pass
            time.sleep(.2)
        else: raise RuntimeError('strict_fixture_api_start_deadline')
        for case in ('valid', 'length', 'unknown_finish', 'partial_fact', 'duplicate_facts', 'fenced_json',
                     'repair_json', 'entity_coercion', 'unknown_fact_field', 'nonfinite_json'):
            MODE['case'] = case;bank = 'strict-'+RUN+'-'+case;document = 'doc-'+case
            body = {'items': [{'content': 'Fixture native port is 8123.', 'document_id': document,
                              'timestamp': '2026-10-09T00:00:00Z'}], 'async': True, 'operation_id': str(uuid.uuid4())}
            job = 'retain:'+uuid.uuid4().hex
            DB.create(job, bank, 'retain', JobLimits(1, 1, 12000, 3200, time.time()+90), payload_hash(body))
            before = len(REPORT['fixture_calls']);code, submitted = request('POST', '/v1/default/banks/'+bank+'/memories', body, job)
            if code != 200: raise RuntimeError('strict_fixture_retain_not_queued:'+case)
            deadline = time.monotonic()+50
            while time.monotonic()<deadline:
                record = DB.get(job)
                if record['status'] != 'ACTIVE': break
                time.sleep(.1)
            time.sleep(.5)
            record = DB.get(job);op = submitted['operation_id']
            status_code, operation = request('GET', '/v1/default/banks/'+bank+'/operations/'+op)
            document_code, readback = request('GET', '/v1/default/banks/'+bank+'/documents/'+document)
            memory_count = readback.get('memory_unit_count', 0) if document_code == 200 else 0
            expected = 'COMPLETED' if case == 'valid' else 'FAILED'
            positive = case == 'valid'
            actual = (record['status'] == expected and record['calls'] == 1 and record['rounds'] == 1
                      and len(REPORT['fixture_calls']) == before+1 and record['prompt_charged'] == 20
                      and record['completion_charged'] == 5 and len(record['call_records']) == 1
                      and record['call_records'][0]['status'] == 'SETTLED' and status_code == 200
                      and operation['status'] == ('completed' if positive else 'failed')
                      and ((memory_count == 1) if positive else (memory_count == 0)))
            evidence = {'case': case, 'status': 'PASS' if actual else 'FAIL', 'job': record,
                        'operation': operation, 'memory_unit_count': memory_count, 'fixture_dispatches': len(REPORT['fixture_calls'])-before,
                        'canonical_ack_eligible': positive and operation['status'] == 'completed',
                        'negative_no_operation_completion_no_memory_units': not positive and operation['status'] == 'failed' and memory_count == 0,
                        'global_remaining': GLOBAL.remaining(), 'global_requests_remaining': GLOBAL.requests_remaining()}
            REPORT['cases'].append(evidence);save();print(json.dumps({'case': case, 'status': evidence['status']}), flush=True)
            if not actual: raise RuntimeError('strict_fixture_semantic_or_accounting_gate_failed:'+case)
        REPORT['status'] = 'PASS_ACTUAL_STRICT_RETAIN_BOUNDARY_STUB_ONLY';save()
    except BaseException as error:
        REPORT.update(status='FAIL_ACTUAL_STRICT_RETAIN_BOUNDARY', error_type=type(error).__name__, error=str(error));save();raise
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.wait(timeout=15)
            except subprocess.TimeoutExpired: process.kill();process.wait(timeout=3)
        log.close();counter.stop()
        for server in (gate, backend): server.shutdown();server.server_close()
        REPORT.update(finished_at=datetime.now(timezone.utc).isoformat(), owned_api_stopped=process.poll() is not None);save()
        print(json.dumps({'status': REPORT['status'], 'receipt': '/job-state/strict-retain-result.json', 'real_model_calls': 0}), flush=True)


if __name__ == '__main__': main()
