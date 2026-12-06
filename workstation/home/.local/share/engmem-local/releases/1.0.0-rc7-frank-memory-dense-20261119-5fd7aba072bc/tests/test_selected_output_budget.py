"""Real private HTTP gate/provider and durable SQLite accounting; zero hosted calls."""
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from engmem.config import load, output_limits
from engmem.job_budget import JobLedger, payload_hash
from engmem.llmgate import Ledger, ModelSelection, make_handler, prepare_payload, prepare_selected_payload


PAYLOAD = {'messages': [{'role': 'user', 'content': 'Private canonical fixture; extract one JSON object.'}],
           'max_tokens': 3200, 'response_format': {'type': 'json_object'}}
WIRE = {'thinking': {'type': 'enabled', 'clear_thinking': True}, 'reasoning_effort': 'max'}
BASE = {'backend_kind': 'cloud-openai', 'model': 'glm-private-fixture', 'max_tokens': 3200,
        'max_prompt_tokens': 12000, 'quiet_seconds': 0, 'hold_seconds': 0,
        'require_jobs': True, 'request_timeout_seconds': 5, 'tokenizer': {'identity': 'private-fixture'}}
SELECTED = {'kind': 'direct', 'wire': WIRE}


class Monitor:
    last_sample = {'fixture': 'private-alive'}
    identity_changes = 0
    collisions = 0
    def quiet_for(self): return 1000
    def admit(self, seconds): return True
    def finish(self): pass


class OutputPolicy(unittest.TestCase):
    def setUp(self):
        self.counter = patch('engmem.llmgate._cloud_count', return_value=900)
        self.counter.start(); self.addCleanup(self.counter.stop)

    def test_absent_or_zero_policy_preserves_old_ceiling_exactly(self):
        expected = prepare_payload(PAYLOAD, BASE)
        for cfg in (BASE, {**BASE, 'reasoning_headroom_tokens': 0}):
            self.assertEqual(prepare_selected_payload(PAYLOAD, cfg, SELECTED,
                retain_job=True, reserving=True), expected)

    def test_explicit_policy_plans_shared_total_once_preserving_base_request(self):
        cfg = {**BASE, 'reasoning_headroom_tokens': 4992}
        raw, cap, charged = prepare_selected_payload(PAYLOAD, cfg, SELECTED, retain_job=True, reserving=True)
        self.assertEqual((cap, charged), (8192, 20192))
        self.assertEqual(PAYLOAD['max_tokens'], 3200)
        self.assertEqual(prepare_selected_payload(json.loads(raw), cfg, SELECTED, retain_job=True), (raw, cap, charged))

    def test_low_disabled_local_and_nonretain_keep_the_existing_limit(self):
        cfg = {**BASE, 'reasoning_headroom_tokens': 4992}
        cases = [({'kind': 'direct', 'wire': {**WIRE, 'reasoning_effort': 'low'}}, True),
                 ({'kind': 'direct', 'wire': {'thinking': {'type': 'disabled'}, 'reasoning_effort': 'max'}}, True),
                 ({'kind': 'local', 'wire': WIRE}, True), (SELECTED, False), (None, True)]
        for selected, retain in cases:
            self.assertEqual(prepare_selected_payload(PAYLOAD, cfg, selected, retain_job=retain,
                reserving=True), prepare_payload(PAYLOAD, cfg))

    def test_a_routed_thinking_variant_gets_the_shared_total_and_none_or_no_variant_does_not(self):
        cfg = {**BASE, 'backend_kind': 'opencode', 'reasoning_headroom_tokens': 4992}
        routed = {'kind': 'opencode', 'provider': 'opencode', 'id': 'muse', 'variant': 'high'}
        raw, cap, charged = prepare_selected_payload(PAYLOAD, cfg, routed, retain_job=True, reserving=True)
        self.assertEqual((cap, charged, json.loads(raw)['max_tokens']), (8192, 12000 + 8192, 8192))
        self.assertEqual(prepare_selected_payload(json.loads(raw), cfg, routed, retain_job=True), (raw, cap, charged))
        for variant in (None, 'none'):
            self.assertEqual(prepare_selected_payload(PAYLOAD, cfg, {**routed, 'variant': variant}, retain_job=True,
                reserving=True), prepare_payload(PAYLOAD, cfg))
        self.assertEqual(prepare_selected_payload(PAYLOAD, cfg, routed, retain_job=False, reserving=True),
                         prepare_payload(PAYLOAD, cfg))

    def test_invalid_policy_fails_before_any_gate_or_reservation(self):
        for extra in (-1, True, 62337, float('nan'), '4992'):
            with self.assertRaisesRegex(ValueError, 'invalid_reasoning_output_headroom'):
                output_limits({**BASE, 'reasoning_headroom_tokens': extra})
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / 'config.json'
            p.write_text(json.dumps({'llm_gate': {'max_tokens': 3200, 'reasoning_headroom_tokens': 62337}}))
            with self.assertRaises(ValueError): load(p)

    def test_declared_schema_not_duplicated_by_budget_planning(self):
        payload = {**PAYLOAD, 'response_format': {'type': 'json_schema', 'json_schema': {
            'name': 'facts', 'schema': {'type': 'object', 'properties': {'facts': {'type': 'array'}}}}}}
        raw, _, _ = prepare_selected_payload(payload, {**BASE, 'reasoning_headroom_tokens': 4992},
                                             SELECTED, retain_job=True, reserving=True)
        sent = json.loads(raw)
        self.assertEqual(len(sent['messages']), 2)
        self.assertEqual(sent['response_format'], {'type': 'json_object'})


class ActualHttpJobGate(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.seen = []; self.finish = 'stop'; self.provider_delay = 0; self.provider_status = 200
        fixture = self

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.seen.append(payload)
                time.sleep(fixture.provider_delay)
                if fixture.provider_status != 200:
                    raw = b'{"error":"private_provider_fault"}'
                    self.send_response(fixture.provider_status)
                    self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(raw)))
                    self.end_headers(); self.wfile.write(raw); return
                completion = 3200 if fixture.finish == 'length' else 1200
                result = {'model': 'glm-private-fixture', 'choices': [{'finish_reason': fixture.finish,
                    'message': {'role': 'assistant', 'content': '{"facts":[]}' if fixture.finish == 'stop' else '{'}}],
                    'usage': {'prompt_tokens': 4365, 'completion_tokens': completion,
                        'completion_tokens_details': {'reasoning_tokens': 3199 if fixture.finish == 'length' else 900},
                        'total_tokens': 4365 + completion}}
                raw = json.dumps(result).encode(); self.send_response(200)
                self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                try: self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError): pass

        self.provider = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
        self.provider.daemon_threads = True
        self.provider_thread = threading.Thread(target=self.provider.serve_forever, daemon=True); self.provider_thread.start()
        self.addCleanup(self.provider.server_close); self.addCleanup(self.provider.shutdown)
        backend = 'http://127.0.0.1:' + str(self.provider.server_port)
        choices = {'fixture/glm': {'backend': backend, 'model': 'glm-private-fixture', 'default_variant': 'max',
            'tokenizer': BASE['tokenizer'], 'variants': {'max': WIRE, 'low': {**WIRE, 'reasoning_effort': 'low'}}}}
        self.controls = self.root/'controls.json'; self.controls.write_text('{"model":"fixture/glm#max"}')
        self.selection = ModelSelection({'controls': str(self.controls), 'status': str(self.root/'selection.json'),
                                         'default': 'fixture/glm#max', 'choices': choices}, {'fixture/glm': 'fake-fixture-key'})
        self.jobs = JobLedger(self.root/'jobs.db', allowed_root=self.root)
        self.global_ledger = Ledger(self.root/'global.jsonl', 100000, max_requests=10)
        self.stats = {k: 0 for k in ('completed', 'rejected_budget', 'rejected_busy', 'rejected_concurrency', 'backend_errors')}
        self.counter = patch('engmem.llmgate._cloud_count', return_value=900)
        self.counter.start(); self.addCleanup(self.counter.stop)
        self.cfg = {**BASE, 'backend': backend, 'reasoning_headroom_tokens': 4992}
        handler = make_handler(self.cfg, 'fake-gate-token', Monitor(), self.global_ledger, self.stats,
                               self.jobs, 'fake-fixture-key', self.selection)
        self.gate = ThreadingHTTPServer(('127.0.0.1', 0), handler); self.gate.daemon_threads = True
        self.gate_thread = threading.Thread(target=self.gate.serve_forever, daemon=True); self.gate_thread.start()
        self.addCleanup(self.gate.server_close); self.addCleanup(self.gate.shutdown)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, path, body=None, headers=None):
        raw = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request('http://127.0.0.1:' + str(self.gate.server_port) + path, data=raw,
            headers={'Authorization': 'Bearer fake-gate-token', 'Content-Type': 'application/json', **(headers or {})})
        try:
            with self.opener.open(r, timeout=5) as response: return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error: return error.code, json.loads(error.read())

    def create(self, completion=10000, kind='retain', charged=0, job_id='own-job'):
        self.jobs.create(job_id, 'own-bank', kind, {'max_rounds': 1, 'max_calls': 1, 'max_prompt_tokens': 40000,
            'max_completion_tokens': completion, 'deadline': time.time()+60}, payload_hash(PAYLOAD))
        round = self.jobs.reserve_round(job_id, 'own-round', payload_hash(PAYLOAD))
        fence = self.jobs.start_round(job_id, round['round_id'], 'fixture-worker')
        return {'job_id': job_id, 'round_id': round['round_id'], 'fence': fence, 'payload': PAYLOAD}

    def dispatch(self, grant, body=None):
        return self.request('/v1/chat/completions', body or grant['payload'], {
            'X-Engmem-Job-ID': grant['job_id'], 'X-Engmem-Reservation-ID': grant['reservation_id']})

    def test_single_real_http_request_keeps_max_and_reserves_full_shared_cap(self):
        code, grant = self.request('/internal/job/reserve', self.create())
        self.assertEqual(code, 200); self.assertEqual(grant['payload']['max_tokens'], 8192)
        before = self.jobs.get('own-job')
        self.assertEqual((before['calls'], before['completion_charged']), (1, 8192))
        self.assertEqual(len(self.seen), 0)
        code, returned = self.dispatch(grant)
        self.assertEqual(code, 200); self.assertEqual(len(self.seen), 1)
        self.assertEqual(self.seen[0]['max_tokens'], 8192)
        self.assertEqual(self.seen[0]['reasoning_effort'], 'max'); self.assertEqual(self.seen[0]['thinking'], WIRE['thinking'])
        self.assertEqual(returned['choices'][0]['finish_reason'], 'stop')
        after = self.jobs.get('own-job')
        # Hosted job limits retain the conservative prompt charge; global usage
        # below records the provider's actual count. This is the existing policy.
        self.assertEqual((after['calls'], after['prompt_charged'], after['completion_charged']), (1, 12000, 1200))
        self.assertEqual(self.global_ledger.remaining(), 100000-5565)
        code, _ = self.dispatch(grant); self.assertNotEqual(code, 200); self.assertEqual(len(self.seen), 1)

    def test_insufficient_job_completion_budget_prevents_provider_dispatch(self):
        code, result = self.request('/internal/job/reserve', self.create(completion=8191))
        self.assertEqual(code, 429); self.assertEqual(len(self.seen), 0)
        self.assertEqual(self.jobs.get('own-job')['status'], 'BUDGET_EXHAUSTED')
        self.assertEqual(self.global_ledger.remaining(), 100000)

    def test_truncated_output_remains_charged_and_cannot_pass_strict_engine(self):
        self.finish = 'length'
        code, grant = self.request('/internal/job/reserve', self.create()); self.assertEqual(code, 200)
        code, result = self.dispatch(grant); self.assertEqual(code, 200)
        self.assertEqual(result['choices'][0]['finish_reason'], 'length')
        job = self.jobs.get('own-job'); self.assertEqual(job['call_records'][0]['status'], 'SETTLED')
        self.assertEqual((job['prompt_charged'], job['completion_charged']), (12000, 3200))
        self.assertEqual(self.global_ledger.remaining(), 100000-7565)
        self.assertEqual(self.stats['truncated_outputs'], 1)
        self.selection.current()  # A read is not a new successful call.
        status = json.loads((self.root/'selection.json').read_text())
        self.assertEqual(status['active'], 'fixture/glm#max'); self.assertEqual(status['error'], 'memory_model_output_truncated')
        code, state = self.request('/internal/status'); self.assertEqual(code, 200)
        self.assertEqual(state['last_output_status'], 'truncated')
        self.assertEqual(state['selection']['error'], 'memory_model_output_truncated')
        code, models = self.request('/v1/models'); self.assertEqual(code, 200)
        self.assertEqual(json.loads((self.root/'selection.json').read_text())['error'], 'memory_model_output_truncated')
        # Execute the actual installed strict validator, without constructing an engine.
        path = Path('/home/frank/.local/share/engineering-memory/releases/1.0.0-rc7-research-memory-e1fa207d00827fbd/production/attempt4/hindsight/overlay/hindsight_api/engmem_retain_policy.py')
        spec = importlib.util.spec_from_file_location('private_strict_retain_policy', path)
        strict = importlib.util.module_from_spec(spec); spec.loader.exec_module(strict)
        with self.assertRaisesRegex(ValueError, 'engmem_retain_complete_stop_required'):
            strict.validate_response(result, object())

    def test_abort_after_reservation_and_changed_payload_never_contact_provider(self):
        code, grant = self.request('/internal/job/reserve', self.create()); self.assertEqual(code, 200)
        code, _ = self.dispatch(grant, {**grant['payload'], 'max_tokens': 8191})
        self.assertNotEqual(code, 200); self.assertEqual(len(self.seen), 0)
        self.jobs.cancel('own-job')
        code, _ = self.dispatch(grant); self.assertEqual(code, 429); self.assertEqual(len(self.seen), 0)

    def test_nonretain_job_keeps_old_ceiling_with_same_explicit_config(self):
        code, grant = self.request('/internal/job/reserve', self.create(kind='reflect'))
        self.assertEqual(code, 200); self.assertEqual(grant['payload']['max_tokens'], 3200)
        self.assertEqual(len(self.seen), 0)

    def test_no_response_is_unknown_charged_and_never_replayed(self):
        self.cfg['request_timeout_seconds'] = 1
        self.provider_delay = 1.8
        code, grant = self.request('/internal/job/reserve', self.create()); self.assertEqual(code, 200)
        started = time.monotonic()
        code, result = self.dispatch(grant)
        self.assertEqual(code, 503)
        self.assertEqual(result['error'], 'backend_unavailable_or_unverified')
        self.assertLess(time.monotonic()-started, 1.7)
        # The HTTP reply can precede the handler's durable finally settlement.
        # Observe that actual transition rather than treating503 as worker death.
        deadline = time.monotonic()+1
        job = self.jobs.get('own-job')
        while job['call_records'][0]['status'] != 'UNKNOWN' and time.monotonic() < deadline:
            time.sleep(.01); job = self.jobs.get('own-job')
        self.assertEqual(job['status'], 'AMBIGUOUS')
        self.assertEqual(job['call_records'][0]['status'], 'UNKNOWN')
        self.assertEqual((job['prompt_charged'], job['completion_charged']), (12000, 8192))
        self.assertEqual(self.global_ledger.remaining(), 100000-20192)
        self.assertEqual(len(self.seen), 1)
        code, state = self.request('/internal/status'); self.assertEqual(code, 200)
        self.assertEqual(state['last_output_status'], 'unknown')
        self.assertTrue(state['selection']['error'].startswith('memory_model_call_unverified:'))
        code, _ = self.dispatch(grant); self.assertNotEqual(code, 200)
        self.assertEqual(len(self.seen), 1)

    def test_slow_verified_response_allows_independent_lease_renewal(self):
        self.provider_delay = .6
        created = self.create()
        self.jobs.heartbeat('own-job', created['round_id'], created['fence'], lease_seconds=.2)
        code, grant = self.request('/internal/job/reserve', created); self.assertEqual(code, 200)
        pulses = []; stop = threading.Event()
        def pulse():
            while not stop.wait(.05):
                self.jobs.heartbeat('own-job', created['round_id'], created['fence'], lease_seconds=.2)
                pulses.append(time.monotonic())
        thread = threading.Thread(target=pulse); thread.start()
        try:
            code, returned = self.dispatch(grant)
            self.assertEqual(code, 200); self.assertEqual(returned['choices'][0]['finish_reason'], 'stop')
            self.assertGreaterEqual(len(pulses), 5)
            self.assertEqual(self.jobs.get('own-job')['call_records'][0]['status'], 'SETTLED')
            code, state = self.request('/internal/status'); self.assertEqual(code, 200)
            self.assertEqual(state['last_output_status'], 'returned')
            self.assertIsNone(state['selection']['error'])
        finally:
            stop.set(); thread.join(timeout=2)

    def test_provider_http_error_replaces_previous_output_status_without_replay(self):
        code, first = self.request('/internal/job/reserve', self.create()); self.assertEqual(code, 200)
        self.assertEqual(self.dispatch(first)[0], 200)
        self.provider_status = 502
        code, grant = self.request('/internal/job/reserve', self.create(job_id='own-second')); self.assertEqual(code, 200)
        self.assertEqual(self.dispatch(grant)[0], 502)
        deadline = time.monotonic()+1
        job = self.jobs.get('own-second')
        while job['call_records'][0]['status'] != 'UNKNOWN' and time.monotonic()<deadline:
            time.sleep(.01); job = self.jobs.get('own-second')
        self.assertEqual(job['status'], 'AMBIGUOUS')
        self.assertEqual((job['prompt_charged'], job['completion_charged']), (12000, 8192))
        self.assertEqual(self.global_ledger.remaining(), 100000-5565-20192)
        code, state = self.request('/internal/status'); self.assertEqual(code, 200)
        self.assertEqual(state['last_output_status'], 'unknown')
        self.assertEqual(state['selection']['error'], 'memory_model_http_502')
        self.assertNotEqual(self.dispatch(grant)[0], 200); self.assertEqual(len(self.seen), 2)


class DeliveryRetryHealing(unittest.TestCase):
    def test_item_retry_generates_distinct_operation_id(self):
        from engmem.deliver import Deliverer
        from engmem.scope import FIELDS
        from unittest.mock import MagicMock
        deliverer = MagicMock(spec=Deliverer)
        deliverer.epoch = None
        deliverer.h = {'engine_commit': 'test-commit', 'service_instance_id': 'inst-1', 'privacy_epoch': 2}
        scope = {f: f'test-{f}' for f in FIELDS}
        d1 = {'body': {'text': 'sample episode text', 'metadata': {'scope': scope}}, 'lane': 'episodes',
              'document_id': 'doc1', 'payload_hash': 'h1', 'attempts': 1}
        d2 = {**d1, 'attempts': 2}
        bank1, op1, body1 = Deliverer._item(deliverer, d1, check_admission=False)
        bank2, op2, body2 = Deliverer._item(deliverer, d2, check_admission=False)
        self.assertEqual(bank1, bank2)
        self.assertNotEqual(op1, op2)

    def test_reconcile_quarantined_rescues_failed_operations(self):
        from engmem.deliver import Deliverer
        from unittest.mock import MagicMock
        deliverer = MagicMock(spec=Deliverer)
        deliverer.stats = {'reconciled': 0, 'last_error': None}
        mock_store = MagicMock()
        mock_store.max_attempts = 5
        quarantined_item = {
            'delivery_id': 'del-1',
            'body_json': json.dumps({'metadata': {'scope': {'repo': 'test'}}, 'items': [{'content': 'test text'}]}),
            'action': 'retain',
            'attempts': 1,
            'document_id': 'doc-1',
            'payload_hash': 'phash-1',
            'lane': 'episodes',
        }
        mock_store.q.return_value = [quarantined_item]
        deliverer.store = mock_store
        deliverer._item.return_value = ('bank-1', 'op-1', {'items': [{'content': 'test text'}]})

        # When Hindsight reports failed, reconcile with delivered=False (retry)
        deliverer.readback.return_value = {'status': 'failed'}
        Deliverer.reconcile_quarantined(deliverer)
        mock_store.reconcile.assert_called_with('del-1', delivered=False, reason='operation_failed_retry')
        self.assertEqual(deliverer.stats['reconciled'], 1)

        # When Hindsight reports completed, reconcile with delivered=True (ack)
        mock_store.reset_mock()
        deliverer.stats['reconciled'] = 0
        deliverer.readback.return_value = {'status': 'completed'}
        Deliverer.reconcile_quarantined(deliverer)
        mock_store.reconcile.assert_called_with('del-1', delivered=True, receipt={'status': 'completed'}, reason='readback_completed')
        self.assertEqual(deliverer.stats['reconciled'], 1)

    def test_job_id_on_retry_avoids_stopped_state(self):
        from engmem.store import digest
        from engmem.job_budget import JobStopped
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = JobLedger(root / 'jobs.db', allowed_root=root)
            limits = {'max_rounds': 1, 'max_calls': 1, 'max_prompt_tokens': 1000,
                      'max_completion_tokens': 1000, 'deadline': time.time() + 100}
            did = 'del-123'
            bank = 'bank-1'
            job_key_1 = [bank, did]
            job_id_1 = 'retain:' + digest(job_key_1)
            jobs.create(job_id_1, bank, 'retain', limits, '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef')

            # Force first job into terminal state
            with jobs._tx() as db:
                row = jobs._row(db, job_id_1)
                try:
                    jobs._terminal(db, row, 'FAILED', 'test failure')
                except JobStopped:
                    pass

            with self.assertRaises(JobStopped):
                jobs.checkpoint(job_id_1)

            # Retry produces distinct job_id
            job_key_2 = [bank, did, 2]
            job_id_2 = 'retain:' + digest(job_key_2)
            self.assertNotEqual(job_id_1, job_id_2)
            jobs.create(job_id_2, bank, 'retain', limits, 'fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210')
            active = jobs.checkpoint(job_id_2)
            self.assertEqual(active['status'], 'ACTIVE')


if __name__ == '__main__': unittest.main()
