"""The real gate, durable job ledger and OpenCode request form, against a stand-in for OpenCode: what a retain answer does
to its job and its caller. A model that answered without the structured call must end its job FAILED, retryable: an AMBIGUOUS
job would quarantine a document for a call that is over and left nothing behind."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from engmem.job_budget import JobLedger, JobLimits, payload_hash
from engmem.llmgate import Ledger, make_handler, OPENCODE_KIND
from engmem.tests.test_gate_conform import fact, SCHEMA

MODEL = 'local-qwen-auto/qwen-27b'
FORMAT = {'type': 'json_schema', 'json_schema': {'name': 'response', 'strict': True, 'schema': SCHEMA}}


class Selection:
    def __init__(self, url):
        self.opencode = self
        self.url = url
        self.reports = []

    def registration(self):
        return self.url, {}

    def current(self):
        return {'kind': OPENCODE_KIND, 'ref': MODEL + '#low', 'choice': MODEL, 'model': MODEL, 'provider': 'local-qwen-auto',
                'id': 'qwen-27b', 'variant': 'low', 'tokenizer': None}

    def for_payload(self, value):
        return self.current()

    def gate_config(self, gcfg, selected):
        return {**gcfg, 'backend_kind': OPENCODE_KIND, 'model': selected['model'], 'tokenizer': None}

    def report(self, selected, failure=None):
        self.reports.append(failure)


class Lane:
    last_sample = {'ready': True}
    identity_changes = collisions = 0
    g = {'quiet_seconds': 0}

    def quiet_for(self):
        return 99.0

    def admit(self, _):
        return True

    def finish(self):
        pass


class Routed(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.answer = (200, {})
        self.seen = []
        test = self

        class Core(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                test.seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                code, body = test.answer
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.core = ThreadingHTTPServer(('127.0.0.1', 0), Core)
        threading.Thread(target=self.core.serve_forever, daemon=True).start()
        self.addCleanup(self.core.shutdown)
        self.jobs = JobLedger(self.dir.name + '/jobs.db', allowed_root=self.dir.name)
        self.ledger = Ledger(self.dir.name + '/ledger.jsonl', None)
        self.selection = Selection('http://127.0.0.1:%d' % self.core.server_address[1])
        self.stats = {'completed': 0, 'rejected_busy': 0, 'rejected_budget': 0, 'rejected_concurrency': 0, 'backend_errors': 0}
        gcfg = {'model': MODEL, 'max_tokens': 8192, 'quiet_seconds': 0, 'hold_seconds': 5, 'max_prompt_tokens': 12000,
                'request_timeout_seconds': 30, 'backend_kind': 'routed'}
        self.gate = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(gcfg, 'key', Lane(), self.ledger, self.stats, self.jobs,
                                                                       selection=self.selection, shared_lanes={'local-qwen-auto': Lane()}))
        threading.Thread(target=self.gate.serve_forever, daemon=True).start()
        self.addCleanup(self.gate.shutdown)

    def post(self, path, body, headers=None):
        request = urllib.request.Request('http://127.0.0.1:%d%s' % (self.gate.server_address[1], path), data=json.dumps(body).encode(),
                                         headers={'Authorization': 'Bearer key', 'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def call(self, attempt=None, job='retain:' + 'a' * 64):
        limits = JobLimits(max_rounds=1, max_calls=8, max_prompt_tokens=65536, max_completion_tokens=16000, deadline=time.time() + 300)
        self.jobs.create(job, 'bank', 'retain', limits, payload_hash({'x': job}), attempt=attempt)
        round_id = self.jobs.reserve_round(job, 'r1', payload_hash({'r': 1}))['round_id']
        fence = self.jobs.start_round(job, round_id, 'test')
        payload = {'model': MODEL, 'messages': [{'role': 'user', 'content': 'extract'}], 'max_tokens': 3200, 'response_format': FORMAT}
        code, grant = self.post('/internal/job/reserve', {'job_id': job, 'round_id': round_id, 'fence': fence, 'payload': payload})
        self.assertEqual(code, 200, grant)
        return self.post('/v1/chat/completions', grant['payload'], {'X-Engmem-Job-ID': job, 'X-Engmem-Reservation-ID': grant['reservation_id']})

    def answered(self, content):
        self.answer = (200, {'data': {'model': {'providerID': 'local-qwen-auto', 'id': 'qwen-27b', 'variant': 'low'},
                                      'message': {'role': 'assistant', 'content': content}, 'finishReason': 'stop',
                                      'usage': {'inputTokens': 100, 'outputTokens': 50}}})

    def test_the_schema_reaches_opencode_and_the_stray_field_does_not_reach_the_engine(self):
        self.answered(json.dumps({'facts': [fact(waitedMs=1)]}))
        code, reply = self.call()
        self.assertEqual(code, 200)
        self.assertEqual(self.seen[0]['responseFormat']['json_schema']['schema'], SCHEMA)
        self.assertEqual(json.loads(reply['choices'][0]['message']['content']), {'facts': [fact()]})
        self.assertEqual(self.stats['answers_conformed'], 1)

    def test_a_first_attempt_is_at_zero_and_a_retry_differs(self):
        self.answered(json.dumps({'facts': [fact()]}))
        self.call()
        self.assertEqual(self.seen[-1]['temperature'], 0)
        self.call(attempt=2, job='retain:' + 'b' * 64)
        self.assertEqual(self.seen[-1]['temperature'], 0.2)

    def test_a_model_without_the_structured_call_fails_its_job_and_holds_nobody_off(self):
        self.answer = (503, {'_tag': 'ServiceUnavailableError', 'message': 'did not return the structured result', 'service': 'local-qwen-auto',
                             'failure': {'category': 'response_unknown', 'generation': 'unknown', 'reason': 'structured_result_missing'}})
        job = 'retain:' + 'c' * 64
        code, reply = self.call(job=job)
        self.assertEqual(code, 502)
        self.assertEqual(reply['reason'], 'structured_result_missing')
        time.sleep(.05)
        record = self.jobs.get(job)
        self.assertNotEqual(record['status'], 'AMBIGUOUS')
        self.assertEqual([c['status'] for c in record['call_records']], ['SETTLED'])
        self.assertEqual(self.selection.reports, [])
        # the next call is not held off
        self.answered(json.dumps({'facts': [fact()]}))
        self.assertEqual(self.call(job='retain:' + 'd' * 64)[0], 200)

    def test_another_unknown_outcome_stays_unknown(self):
        self.answer = (503, {'failure': {'category': 'response_unknown', 'generation': 'unknown', 'reason': 'something_else'}})
        job = 'retain:' + 'e' * 64
        self.assertEqual(self.call(job=job)[0], 502)
        # The gate replies, then records the outcome it cannot verify.
        deadline = time.time() + 5
        while self.jobs.get(job)['status'] != 'AMBIGUOUS' and time.time() < deadline:
            time.sleep(.01)
        self.assertEqual(self.jobs.get(job)['status'], 'AMBIGUOUS')


if __name__ == '__main__':
    unittest.main()
