"""Memory model selection (OpenCode bottom-bar Memory item): in-memory handler, fake backends."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engmem.llmgate import CloudLaneMonitor, Ledger, ModelSelection, SelectionRejected, make_handler

ROOT = Path(__file__).resolve().parents[1]
TOKENIZERS = Path('/home/frank/.local/share/opencode/tokenizers')


def tokenizer(family):
    path = TOKENIZERS/family/'tokenizer.json'
    digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ''
    return {'path': str(path), 'sha256': digest, 'identity': 'cloud-body-estimate:' + digest}


def effort(thinking):
    return {'none': {'thinking': {'type': 'disabled'}},
            **{level: {'thinking': thinking, 'reasoning_effort': level} for level in ('low', 'high', 'max')}}


CHOICES = {
    'zai-coding-plan/glm-5.3-flash': {'backend': 'https://zai.example.invalid/v4', 'model': 'glm-5.3-flash',
        'credential_file': 'zai.credential', 'tokenizer': tokenizer('glm-5.3'), 'default_variant': 'low',
        'variants': effort({'type': 'enabled', 'clear_thinking': True})},
    'deepseek/deepseek-flash': {'backend': 'https://deepseek.example.invalid/v1', 'model': 'deepseek-flash',
        'credential_file': 'deepseek.credential', 'tokenizer': tokenizer('deepseek-v4'), 'default_variant': 'high',
        'variants': effort({'type': 'enabled'})},
}
CREDENTIALS = {'zai-coding-plan/glm-5.3-flash': 'zai-secret', 'deepseek/deepseek-flash': 'deepseek-secret'}
CFG = {'backend_kind': 'cloud-openai', 'backend': 'https://zai.example.invalid/v4', 'model': 'glm-5.3-flash',
       'max_tokens': 64, 'max_prompt_tokens': 12000, 'hold_seconds': 0, 'quiet_seconds': 0,
       'tokenizer': CHOICES['zai-coding-plan/glm-5.3-flash']['tokenizer']}
PAYLOAD = {'messages': [{'role': 'user', 'content': 'extract'}], 'max_tokens': 32}


def reply(model):
    return io.BytesIO(json.dumps({'model': model, 'choices': [{'finish_reason': 'stop', 'message': {'content': '{}'}}],
                                  'usage': {'prompt_tokens': 900, 'completion_tokens': 10, 'total_tokens': 910}}).encode())


@unittest.skipUnless(all((TOKENIZERS/f/'tokenizer.json').exists() for f in ('glm-5.3', 'deepseek-v4')), 'pinned tokenizers not installed')
class Selection(unittest.TestCase):
    def setUp(self):
        root = ROOT/'state/tests-gate'; root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root); base = Path(self.temp.name)
        self.ledger = Ledger(base/'ledger.jsonl', 100_000)
        self.controls, self.status = base/'config/controls.json', base/'state/model-selection.json'
        self.selection = ModelSelection({'controls': str(self.controls), 'status': str(self.status),
                                         'default': 'zai-coding-plan/glm-5.3-flash', 'choices': CHOICES}, CREDENTIALS)

    def tearDown(self): self.temp.cleanup()

    def pick(self, model):
        self.controls.parent.mkdir(parents=True, exist_ok=True)
        self.controls.write_text(json.dumps({} if model is None else {'model': model}))

    def invoke(self, backend, payload=PAYLOAD):
        stats = {k: 0 for k in ('completed', 'rejected_busy', 'rejected_budget', 'rejected_concurrency', 'backend_errors')}
        H = make_handler(CFG, 'local-key', CloudLaneMonitor(CFG), self.ledger, stats, None, 'unused', self.selection)
        h = H.__new__(H); h.path = '/v1/chat/completions'; raw = json.dumps(payload).encode()
        h.headers = {'Authorization': 'Bearer local-key', 'Content-Length': str(len(raw))}
        h.rfile = io.BytesIO(raw); h.connection = None; h.reply = lambda code, body: (code, body)
        with patch('engmem.llmgate.urllib.request.urlopen', side_effect=backend) as urlopen:
            return h.do_POST(), stats, urlopen

    def events(self):
        return [json.loads(line) for line in Path(self.ledger.path).read_text().splitlines()] if Path(self.ledger.path).exists() else []

    def test_no_pick_serves_the_default_with_its_default_thinking_and_publishes_choices(self):
        seen = {}
        def backend(request, timeout):
            seen.update(url=request.full_url, auth=request.get_header('Authorization'), body=json.loads(request.data))
            return reply('glm-5.3-flash')
        (code, _), stats, _ = self.invoke(backend)
        self.assertEqual((code, stats['completed']), (200, 1))
        self.assertEqual(seen['url'], 'https://zai.example.invalid/v4/chat/completions')
        self.assertEqual(seen['auth'], 'Bearer zai-secret')
        self.assertEqual(seen['body']['thinking'], {'type': 'enabled', 'clear_thinking': True})
        self.assertEqual(seen['body']['reasoning_effort'], 'low')
        self.assertEqual(self.events()[-1]['selection'], 'zai-coding-plan/glm-5.3-flash#low')
        status = json.loads(self.status.read_text())
        self.assertEqual(status['default'], 'zai-coding-plan/glm-5.3-flash#low')
        self.assertEqual(status['active'], 'zai-coding-plan/glm-5.3-flash#low')
        self.assertEqual(status['selectable']['deepseek/deepseek-flash'], ['high', 'low', 'max', 'none'])
        self.assertIsNone(status['error'])

    def test_a_pick_routes_to_its_backend_credential_tokenizer_and_thinking(self):
        self.pick('deepseek/deepseek-flash#max')
        seen = {}
        def backend(request, timeout):
            seen.update(url=request.full_url, auth=request.get_header('Authorization'), body=json.loads(request.data))
            return reply('deepseek-flash')
        (code, _), stats, _ = self.invoke(backend)
        self.assertEqual((code, stats['completed']), (200, 1))
        self.assertEqual(seen['url'], 'https://deepseek.example.invalid/v1/chat/completions')
        self.assertEqual(seen['auth'], 'Bearer deepseek-secret')
        self.assertEqual((seen['body']['model'], seen['body']['reasoning_effort'], seen['body']['thinking']),
                         ('deepseek-flash', 'max', {'type': 'enabled'}))
        event = self.events()[-1]
        self.assertEqual((event['model'], event['selection']), ('deepseek-flash', 'deepseek/deepseek-flash#max'))
        self.assertEqual(event['tokenizer_identity'], CHOICES['deepseek/deepseek-flash']['tokenizer']['identity'])
        self.assertEqual(json.loads(self.status.read_text())['active'], 'deepseek/deepseek-flash#max')

    def test_an_unserved_pick_is_rejected_before_any_reservation_or_request(self):
        for pick, reason in [('opencode/some-free-model', 'memory_model_not_served'),
                             ('deepseek/deepseek-flash#medium', 'memory_model_variant_not_served'),
                             ('not a ref', 'memory_model_ref_invalid')]:
            self.pick(pick)
            (code, body), stats, urlopen = self.invoke(lambda request, timeout: self.fail('no request may be sent'))
            self.assertEqual((code, body), (503, {'error': 'memory_model_not_selectable', 'reason': reason}))
            self.assertEqual(urlopen.call_count, 0)
            self.assertEqual(self.ledger.remaining(), 100_000)
            status = json.loads(self.status.read_text())
            self.assertEqual((status['active'], status['error']), (None, reason))
        self.pick(None)  # back to the default clears the error
        (code, _), _, _ = self.invoke(lambda request, timeout: reply('glm-5.3-flash'))
        self.assertEqual(code, 200)
        self.assertIsNone(json.loads(self.status.read_text())['error'])

    def test_unreadable_controls_are_rejected_not_defaulted(self):
        self.controls.parent.mkdir(parents=True, exist_ok=True); self.controls.write_text('{')
        with self.assertRaisesRegex(SelectionRejected, 'memory_controls_unreadable'):self.selection.current()
        self.controls.write_text('[]')
        with self.assertRaisesRegex(SelectionRejected, 'memory_controls_unreadable'):self.selection.current()

    def test_a_granted_round_keeps_its_model_across_a_later_pick(self):
        granted = {**PAYLOAD, 'model': 'glm-5.3-flash'}
        self.pick('deepseek/deepseek-flash')
        seen = {}
        def backend(request, timeout):
            seen.update(url=request.full_url, body=json.loads(request.data))
            return reply('glm-5.3-flash')
        (code, _), _, _ = self.invoke(backend, granted)
        self.assertEqual(code, 200)
        self.assertEqual((seen['url'], seen['body']['model'], seen['body']['reasoning_effort']),
                         ('https://zai.example.invalid/v4/chat/completions', 'glm-5.3-flash', 'low'))
        # A payload naming no served model follows the current pick.
        (code, _), _, _ = self.invoke(lambda request, timeout: reply('deepseek-flash'), {**PAYLOAD, 'model': 'other'})
        self.assertEqual(code, 200)

    def test_configuration_is_validated(self):
        base = {'controls': str(self.controls), 'status': str(self.status), 'default': 'zai-coding-plan/glm-5.3-flash', 'choices': CHOICES}
        with self.assertRaisesRegex(ValueError, 'credential'):
            ModelSelection(base, {'zai-coding-plan/glm-5.3-flash': 'zai-secret'})
        twin = {**CHOICES, 'other/glm': {**CHOICES['zai-coding-plan/glm-5.3-flash']}}
        with self.assertRaisesRegex(ValueError, 'unique'):
            ModelSelection({**base, 'choices': twin}, {**CREDENTIALS, 'other/glm': 'x'})
        with self.assertRaises(SelectionRejected):
            ModelSelection({**base, 'default': 'opencode/missing'}, CREDENTIALS)


if __name__ == '__main__':unittest.main()


class FakeOpenCode:
    """The OpenCode catalog and registration, as the gate sees them."""
    def __init__(self, models):
        self.models, self.lookups = models, []

    def model(self, provider, model_id):
        self.lookups.append((provider, model_id))
        return self.models.get((provider, model_id))

    def registration(self):
        return 'http://127.0.0.1:49374', {'Authorization': 'Basic b3BlbmNvZGU6cHc='}


FREE = [{'input': 0, 'output': 0, 'cache': {'read': 0, 'write': 0}}]
PAID = [{'input': 4, 'output': 20, 'cache': {'read': 0.2, 'write': 5}}]
CATALOG = {('opencode', 'big-pickle'): {'providerID': 'opencode', 'id': 'big-pickle', 'cost': FREE, 'variants': []},
           ('opencode', 'claude-opus-5-5'): {'providerID': 'opencode', 'id': 'claude-opus-5-5', 'cost': PAID, 'variants': [{'id': 'high'}]},
           ('opencode-go', 'kimi-k3'): {'providerID': 'opencode-go', 'id': 'kimi-k3', 'cost': PAID, 'variants': [{'id': 'max'}]}}
LOCAL = {'kind': 'local', 'backend': 'http://127.0.0.1:18083', 'model': 'qwen3.8-flash-next', 'gateway_status': 'http://127.0.0.1:18080/switch/status',
         'gateway_model': 'qwen38-flash-next', 'quiet_seconds': 0, 'tokenizer': {'python': '/usr/bin/python3', 'files': {'x': 'y'}},
         'default_variant': 'none', 'variants': {'none': {}}}


class Lane:
    def __init__(self):self.admitted = self.finished = 0
    def admit(self, quiet):self.admitted += 1; return True
    def finish(self):self.finished += 1


@unittest.skipUnless(all((TOKENIZERS/f/'tokenizer.json').exists() for f in ('glm-5.3', 'deepseek-v4')), 'pinned tokenizers not installed')
class RoutedAndLocal(unittest.TestCase):
    def setUp(self):
        root = ROOT/'state/tests-gate'; root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root); base = Path(self.temp.name)
        self.ledger = Ledger(base/'ledger.jsonl', 100_000)
        self.controls, self.status = base/'config/controls.json', base/'state/model-selection.json'
        self.opencode = FakeOpenCode(CATALOG)
        self.selection = ModelSelection({'controls': str(self.controls), 'status': str(self.status),
                                         'default': 'zai-coding-plan/glm-5.3-flash',
                                         'choices': {**CHOICES, 'local-qwen-auto/flash': LOCAL},
                                         'routes': {'opencode': {'filter': 'free'}, 'opencode-go': {'filter': 'all'}}},
                                        CREDENTIALS, self.opencode)
        self.lane = Lane()

    def tearDown(self): self.temp.cleanup()

    def pick(self, model):
        self.controls.parent.mkdir(parents=True, exist_ok=True)
        self.controls.write_text(json.dumps({'model': model}))

    def invoke(self, backend, payload=PAYLOAD, job=None):
        stats = {k: 0 for k in ('completed', 'rejected_busy', 'rejected_budget', 'rejected_concurrency', 'backend_errors')}
        H = make_handler(CFG, 'local-key', CloudLaneMonitor(CFG), self.ledger, stats, None, 'unused', self.selection, self.lane)
        h = H.__new__(H); h.path = '/v1/chat/completions'; raw = json.dumps(payload).encode()
        h.headers = {'Authorization': 'Bearer local-key', 'Content-Length': str(len(raw)), **({'X-Engmem-Job-ID': job} if job else {})}
        h.rfile = io.BytesIO(raw); h.connection = None; h.reply = lambda code, body: (code, body)
        with patch('engmem.llmgate.urllib.request.urlopen', side_effect=backend) as urlopen:
            return h.do_POST(), stats, urlopen

    def events(self):
        return [json.loads(line) for line in Path(self.ledger.path).read_text().splitlines()]

    @staticmethod
    def opencode_reply(model, usage=True, message=None):
        data = {'model': model, 'message': message or {'role': 'assistant', 'content': '{"facts":[]}'}, 'finishReason': 'stop'}
        if usage:data['usage'] = {'inputTokens': 900, 'outputTokens': 10, 'reasoningTokens': 4}
        return io.BytesIO(json.dumps({'data': data}).encode())

    def test_weighted_estimate_matches_opencode_exactly(self):
        from engmem.llmgate import weighted_bound, weighted_count
        vectors = json.loads((ROOT/'tests/fixtures/weighted-token-vectors.json').read_text())['vectors']
        self.assertGreater(len(vectors), 50)
        for v in vectors:
            self.assertEqual(weighted_count(v['text']), v['count'], v['text'][:40])
        self.assertEqual(weighted_bound('a' * 1000), -(-weighted_count('a' * 1000) * 1000 // 878))

    def test_routed_free_model_goes_through_opencode_with_its_session_and_verified_usage(self):
        self.pick('opencode/big-pickle')
        seen = {}
        def backend(request, timeout):
            seen.update(url=request.full_url, auth=request.get_header('Authorization'), body=json.loads(request.data))
            return self.opencode_reply({'providerID': 'opencode', 'id': 'big-pickle'})
        payload = {'messages': [{'role': 'developer', 'content': 'rules'}, {'role': 'user', 'content': [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]}],
                   'max_tokens': 32, 'response_format': {'type': 'json_schema', 'json_schema': {'name': 'x', 'schema': {'type': 'object'}}}}
        (code, body), stats, _ = self.invoke(backend, payload, job='job-42')
        self.assertEqual((code, stats['completed']), (200, 1))
        self.assertEqual(seen['url'], 'http://127.0.0.1:49374/api/experimental/generate/chat')
        self.assertEqual(seen['auth'], 'Basic b3BlbmNvZGU6cHc=')
        self.assertEqual(seen['body']['model'], {'providerID': 'opencode', 'id': 'big-pickle'})
        self.assertEqual(seen['body']['messages'], [{'role': 'system', 'content': 'rules'}, {'role': 'user', 'content': 'ab'}])
        self.assertEqual((seen['body']['maxTokens'], seen['body']['temperature'], seen['body']['session']), (32, 0, 'job-42'))
        self.assertEqual(seen['body']['responseFormat']['type'], 'json_schema')
        completion = json.loads(body)
        self.assertEqual(completion['model'], 'opencode/big-pickle')
        self.assertEqual(completion['usage'], {'prompt_tokens': 900, 'completion_tokens': 10, 'total_tokens': 910})
        self.assertEqual(completion['choices'][0]['message']['content'], '{"facts":[]}')
        event = self.events()[-1]
        self.assertEqual((event['selection'], event['endpoint_type'], event['charged_tokens']), ('opencode/big-pickle', 'opencode-generate-chat', 910))
        self.assertEqual(event['tokenizer_identity'], 'weighted-estimate-floor-0.878')

    def test_routed_tools_and_variant_reach_opencode_and_tool_calls_come_back(self):
        self.pick('opencode-go/kimi-k3#max')
        seen = {}
        call = {'id': 'c1', 'type': 'function', 'function': {'name': 'recall', 'arguments': '{"q":"x"}'}}
        def backend(request, timeout):
            seen.update(body=json.loads(request.data))
            return self.opencode_reply({'providerID': 'opencode-go', 'id': 'kimi-k3', 'variant': 'max'},
                                       message={'role': 'assistant', 'content': None, 'tool_calls': [call]})
        payload = {'messages': [{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c0', 'function': {'name': 'recall', 'arguments': '{}'}}]},
                                {'role': 'tool', 'tool_call_id': 'c0', 'content': 'r'}],
                   'tools': [{'type': 'function', 'function': {'name': 'recall', 'parameters': {'type': 'object'}}}],
                   'tool_choice': {'type': 'function', 'function': {'name': 'recall'}}, 'max_tokens': 64}
        (code, body), _, _ = self.invoke(backend, payload)
        self.assertEqual(code, 200)
        self.assertEqual(seen['body']['model'], {'providerID': 'opencode-go', 'id': 'kimi-k3', 'variant': 'max'})
        self.assertEqual(seen['body']['messages'][1]['tool_calls'], [{'id': 'c0', 'type': 'function', 'function': {'name': 'recall', 'arguments': '{}'}}])
        self.assertEqual(seen['body']['messages'][2], {'role': 'tool', 'content': 'r', 'tool_call_id': 'c0'})
        self.assertEqual(seen['body']['toolChoice'], {'type': 'function', 'function': {'name': 'recall'}})
        self.assertEqual(seen['body']['tools'], [{'type': 'function', 'function': {'name': 'recall', 'parameters': {'type': 'object'}}}])
        self.assertIsInstance(seen['body']['session'], str)
        self.assertEqual(json.loads(body)['choices'][0]['message']['tool_calls'], [call])

    def test_routed_picks_outside_the_filter_or_catalog_are_rejected_without_a_request(self):
        for pick, reason in [('opencode/claude-opus-5-5', 'memory_model_not_free'),
                             ('opencode/gone-model', 'memory_model_not_in_opencode_catalog'),
                             ('opencode-go/kimi-k3#low', 'memory_model_variant_not_served'),
                             ('openrouter/anything', 'memory_model_not_served')]:
            self.pick(pick)
            (code, body), _, urlopen = self.invoke(lambda request, timeout: self.fail('no request may be sent'))
            self.assertEqual((code, body), (503, {'error': 'memory_model_not_selectable', 'reason': reason}))
            self.assertEqual(urlopen.call_count, 0)
        self.assertEqual(self.ledger.remaining(), 100_000)

    def test_a_failing_provider_marks_the_active_pick_until_the_next_success(self):
        import urllib.error
        self.pick('opencode-go/kimi-k3')
        def quota(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 503, 'unavailable', {}, io.BytesIO(
                json.dumps({'_tag': 'ServiceUnavailableError', 'message': 'Go usage limit exceeded', 'service': 'opencode-go'}).encode()))
        (code, _), _, _ = self.invoke(quota)
        self.assertEqual(code, 502)
        status = json.loads(self.status.read_text())
        self.assertEqual((status['active'], status['error']), ('opencode-go/kimi-k3', 'memory_model_http_503: Go usage limit exceeded'))
        (code, _), _, _ = self.invoke(lambda request, timeout: self.opencode_reply({'providerID': 'opencode-go', 'id': 'kimi-k3'}))
        self.assertEqual(code, 200)
        self.assertIsNone(json.loads(self.status.read_text())['error'])

    @staticmethod
    def rejected(request, message, code=400):
        import urllib.error
        return urllib.error.HTTPError(request.full_url, code, 'rejected', {}, io.BytesIO(
            json.dumps({'_tag': 'InvalidRequestError', 'message': message}).encode()))

    def test_a_call_into_a_location_still_loading_its_catalog_is_sent_again_once_it_has_loaded(self):
        self.pick('opencode/big-pickle')
        answers = iter([self.rejected, self.rejected, None])
        def backend(request, timeout):
            fail = next(answers)
            if fail:raise fail(request, 'Model unavailable: opencode/big-pickle')
            return self.opencode_reply({'providerID': 'opencode', 'id': 'big-pickle'})
        with patch('engmem.llmgate.time.sleep'):
            (code, _), stats, urlopen = self.invoke(backend)
        self.assertEqual((code, stats['completed'], stats['backend_errors'], urlopen.call_count), (200, 1, 0, 3))
        self.assertEqual([(e['budget_state'], e['charged_tokens']) for e in self.events()], [('completed', 910)])

    def test_other_rejections_and_a_model_missing_after_the_catalog_loaded_are_not_sent_again(self):
        self.pick('opencode/big-pickle')
        for message, code in [('Model unavailable: opencode/other', 400), ('Variant unavailable for opencode/big-pickle: x', 400),
                              ('Model unavailable: opencode/big-pickle', 503)]:
            (status, _), _, urlopen = self.invoke(lambda request, timeout: (_ for _ in ()).throw(self.rejected(request, message, code)))
            self.assertEqual((status, urlopen.call_count), (502, 1))
        with patch('engmem.llmgate.CATALOG_LOAD_SECONDS', 0.6):
            (status, _), _, urlopen = self.invoke(lambda request, timeout: (_ for _ in ()).throw(
                self.rejected(request, 'Model unavailable: opencode/big-pickle')))
        self.assertEqual(status, 502)
        self.assertIn(urlopen.call_count, (2, 3))
        self.assertEqual(json.loads(self.status.read_text())['error'], 'memory_model_http_400: Model unavailable: opencode/big-pickle')

    def test_unreadable_opencode_registration_costs_nothing(self):
        self.pick('opencode/big-pickle')
        def broken():raise FileNotFoundError('service.json')
        self.opencode.registration = broken
        (code, body), _, urlopen = self.invoke(lambda request, timeout: self.fail('no request may be sent'))
        self.assertEqual((code, body), (503, {'error': 'opencode_unavailable'}))
        self.assertEqual((urlopen.call_count, self.ledger.remaining()), (0, 100_000))

    def test_routed_answer_for_another_model_or_without_usage_is_unverified_and_fully_charged(self):
        self.pick('opencode/big-pickle')
        (code, _), _, _ = self.invoke(lambda request, timeout: self.opencode_reply({'providerID': 'opencode', 'id': 'other'}))
        self.assertEqual(code, 503)
        self.assertEqual((self.events()[-1]['budget_state'], self.events()[-1]['error']), ('unknown', 'ValueError'))
        self.assertEqual(json.loads(self.status.read_text())['error'], 'memory_model_call_unverified:ValueError')
        (code, _), _, _ = self.invoke(lambda request, timeout: self.opencode_reply({'providerID': 'opencode', 'id': 'big-pickle'}, usage=False))
        self.assertEqual(code, 503)
        self.assertEqual((self.events()[-1]['budget_state'], self.events()[-1]['error']), ('unknown', 'ValueError'))
        self.assertEqual(100_000 - self.ledger.remaining(), 2 * 12032)

    def test_routed_prompt_bound_uses_the_weighted_estimate_over_its_floor(self):
        from engmem.llmgate import _opencode_payload
        g = self.selection.gate_config(CFG, self.selection.resolve('opencode/big-pickle'))
        big = {'messages': [{'role': 'user', 'content': '1' * 9000}], 'model': 'opencode/big-pickle', 'max_tokens': 8, 'temperature': 0}
        with self.assertRaisesRegex(ValueError, 'prompt_token_limit'):_opencode_payload(big, g, 8)
        with self.assertRaisesRegex(ValueError, 'stop_sequences'):_opencode_payload({**big, 'stop': ['x'], 'messages': [{'role': 'user', 'content': 'x'}]}, g, 8)

    def test_local_qwen_waits_for_its_own_lane_and_verifies_the_exact_prompt_count(self):
        self.pick('local-qwen-auto/flash')
        seen = {}
        def backend(request, timeout):
            seen.update(url=request.full_url, auth=request.get_header('Authorization'), body=json.loads(request.data))
            return io.BytesIO(json.dumps({'model': 'qwen3.8-flash-next', 'choices': [{'finish_reason': 'stop', 'message': {'content': '{}'}}],
                                          'usage': {'prompt_tokens': 77, 'completion_tokens': 5, 'total_tokens': 82}}).encode())
        with patch('engmem.llmgate.NativeCounter.count', return_value=77):
            (code, _), _, _ = self.invoke(backend)
        self.assertEqual(code, 200)
        self.assertEqual((self.lane.admitted, self.lane.finished), (1, 1))
        self.assertEqual(seen['url'], 'http://127.0.0.1:18083/v1/chat/completions')
        self.assertIsNone(seen['auth'])
        self.assertEqual(seen['body']['chat_template_kwargs'], {'enable_thinking': False})
        self.assertEqual(self.events()[-1]['endpoint_type'], 'local-openai-compatible-direct')
        with patch('engmem.llmgate.NativeCounter.count', return_value=70):
            (code, _), _, _ = self.invoke(backend)
        self.assertEqual(code, 503)  # the local template count must match exactly
        self.assertEqual(self.events()[-1]['budget_state'], 'unknown')

    def test_a_granted_routed_round_keeps_its_model_and_status_publishes_routes(self):
        self.pick('opencode/big-pickle')
        self.selection.current()
        status = json.loads(self.status.read_text())
        self.assertEqual(status['routes'], {'opencode': {'filter': 'free'}, 'opencode-go': {'filter': 'all'}})
        self.assertEqual(status['selectable']['local-qwen-auto/flash'], ['none'])
        self.pick('zai-coding-plan/glm-5.3-flash')
        kept = self.selection.for_payload({'model': 'opencode/big-pickle'})
        self.assertEqual((kept['kind'], kept['ref']), ('opencode', 'opencode/big-pickle'))

    def test_route_configuration_is_validated(self):
        base = {'controls': str(self.controls), 'status': str(self.status), 'default': 'zai-coding-plan/glm-5.3-flash', 'choices': CHOICES}
        with self.assertRaisesRegex(ValueError, 'route'):
            ModelSelection({**base, 'routes': {'opencode': {'filter': 'paid'}}}, CREDENTIALS, self.opencode)
        with self.assertRaisesRegex(ValueError, 'overlaps'):
            ModelSelection({**base, 'routes': {'deepseek': {'filter': 'all'}}}, CREDENTIALS, self.opencode)
        with self.assertRaisesRegex(ValueError, 'require_opencode'):
            ModelSelection({**base, 'routes': {'opencode': {'filter': 'free'}}}, CREDENTIALS, None)


class OpenCodeCatalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); base = Path(self.temp.name)
        (base/'service.json').write_text(json.dumps({'url': 'http://127.0.0.1:49374/', 'password': 'pw'}))
        from engmem.llmgate import OpenCode
        self.opencode = OpenCode({'registry': str(base/'service.json'), 'catalog_directory': '/home/u/.config/opencode', 'catalog_seconds': 60})

    def tearDown(self): self.temp.cleanup()

    def test_catalog_is_read_with_the_registration_and_cached(self):
        seen = []
        def backend(request, timeout):
            seen.append((request.full_url, request.get_header('Authorization')))
            return io.BytesIO(json.dumps({'data': list(CATALOG.values())}).encode())
        with patch('engmem.llmgate.urllib.request.urlopen', side_effect=backend):
            self.assertEqual(self.opencode.model('opencode', 'big-pickle')['cost'], FREE)
            self.assertIsNone(self.opencode.model('opencode', 'missing'))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], 'http://127.0.0.1:49374/api/model?location%5Bdirectory%5D=%2Fhome%2Fu%2F.config%2Fopencode')
        self.assertEqual(seen[0][1], 'Basic b3BlbmNvZGU6cHc=')

    def test_an_unreachable_catalog_rejects_the_pick(self):
        from engmem.llmgate import SelectionRejected
        with patch('engmem.llmgate.urllib.request.urlopen', side_effect=OSError('refused')):
            with self.assertRaisesRegex(SelectionRejected, 'opencode_catalog_unavailable'):
                self.opencode.model('opencode', 'big-pickle')


class ExplicitModelConfiguration(unittest.TestCase):
    """No implicit model may survive a missing configuration or reach a provider."""

    def test_missing_file_does_not_select_a_model_and_gate_refuses_before_side_effects(self):
        from engmem import config
        from engmem.llmgate import serve
        with tempfile.TemporaryDirectory() as directory:
            cfg = config.load(Path(directory) / 'missing.json')
            self.assertNotIn('model', cfg['llm_gate'])
            self.assertNotIn('gateway_model', cfg['llm_gate'])
            with patch('engmem.config.secret') as secret, patch('engmem.config.state_path') as state, \
                    patch('engmem.llmgate.ThreadingHTTPServer') as listener:
                with self.assertRaisesRegex(ValueError, 'memory_model_configuration_required'):
                    serve(cfg)
                secret.assert_not_called(); state.assert_not_called(); listener.assert_not_called()

    def test_absent_or_empty_model_is_rejected_before_counting_or_network(self):
        from engmem.llmgate import load_selection, prepare_payload
        for model in (None, '', '  ', 7):
            with self.subTest(model=model):
                cfg = {**CFG, 'model': model}
                with patch('engmem.llmgate._cloud_count') as count, \
                        patch('engmem.llmgate.urllib.request.urlopen') as network:
                    with self.assertRaisesRegex(ValueError, 'memory_model_configuration_required'):
                        load_selection({}, cfg)
                    with self.assertRaisesRegex(ValueError, 'memory_model_configuration_required'):
                        prepare_payload(PAYLOAD, cfg)
                    count.assert_not_called(); network.assert_not_called()

    def test_arbitrary_explicit_model_is_preserved_from_config_to_wire(self):
        from engmem import config
        from engmem.llmgate import load_selection, prepare_payload
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            path.write_text(json.dumps({'llm_gate': {**CFG, 'model': 'user-selected-future-v73'}}))
            cfg = config.load(path)['llm_gate']
            self.assertIsNone(load_selection({}, cfg))
            with patch('engmem.llmgate._cloud_count', return_value=7):
                raw, _, _ = prepare_payload({**PAYLOAD, 'model': 'untrusted-incoming-model'}, cfg)
            self.assertEqual(json.loads(raw)['model'], 'user-selected-future-v73')

    def test_local_gate_requires_an_explicit_gateway_identity(self):
        from engmem.llmgate import load_selection
        cfg = {'model': 'user-local-v73'}
        with self.assertRaisesRegex(ValueError, 'memory_gateway_model_configuration_required'):
            load_selection({}, cfg)
        self.assertIsNone(load_selection({}, {**cfg, 'gateway_model': 'user-gateway-v73'}))

    def test_missing_selection_default_cannot_fall_back_to_the_explicit_model(self):
        from engmem.llmgate import load_selection
        for selection in ({}, {'default': None}, {'default': ''}, [], 'future/model'):
            with self.subTest(selection=selection), patch('engmem.config.secret') as secret:
                with self.assertRaisesRegex(ValueError, 'memory_selection_default_configuration_required'):
                    load_selection({}, {**CFG, 'selection': selection})
                secret.assert_not_called()

    def test_selection_only_configuration_uses_its_configured_default_and_variant(self):
        from engmem.llmgate import load_selection, prepare_payload, serve
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            choice = {'model': 'future-v73', 'backend': 'https://future.example.invalid/v1',
                      'credential_file': 'fixture-only', 'tokenizer': None,
                      'default_variant': 'deliberate', 'variants': {'deliberate': {'reasoning_effort': 'deliberate'}}}
            g = {k: v for k, v in CFG.items() if k != 'model'}
            g.update(token_file='fixture-only', credential_file='fixture-only', daily_token_budget=1000,
                     listen_host='127.0.0.1', listen_port=0,
                     selection={'default': 'future-provider/future-v73#deliberate',
                                'controls': str(root / 'controls.json'), 'status': str(root / 'status.json'),
                                'choices': {'future-provider/future-v73': choice}})
            with patch('engmem.config.secret', return_value='fixture-only'):
                selection = load_selection({}, g)
                selected = selection.current()
                self.assertEqual(selected['ref'], 'future-provider/future-v73#deliberate')
                with patch('engmem.llmgate._cloud_count', return_value=7):
                    raw, _, _ = prepare_payload(PAYLOAD, selection.gate_config(g, selected))
                self.assertEqual(json.loads(raw)['model'], 'future-v73')
                with patch('engmem.config.state_path', return_value=root / 'unused'), \
                        patch('engmem.llmgate.CloudLaneMonitor') as monitor, \
                        patch('engmem.llmgate.threading.Thread'), patch('engmem.llmgate.Ledger'), \
                        patch('engmem.llmgate.ThreadingHTTPServer'):
                    serve({'llm_gate': g})
                self.assertEqual(monitor.call_args.args[0]['model'], 'future-v73')
            self.assertNotIn('model', g)

    def test_unconfigured_request_is_rejected_without_backend_or_accounting(self):
        from unittest.mock import Mock
        cfg = {k: v for k, v in CFG.items() if k != 'model'}
        ledger = Mock(); monitor = Mock(); stats = {}
        handler = make_handler(cfg, 'fixture-only', monitor, ledger, stats)
        request = handler.__new__(handler)
        raw = json.dumps(PAYLOAD).encode()
        request.path = '/v1/chat/completions'
        request.headers = {'Authorization': 'Bearer fixture-only', 'Content-Length': str(len(raw))}
        request.rfile = io.BytesIO(raw); request.connection = None
        request.reply = lambda code, body: (code, body)
        with patch('engmem.llmgate.urllib.request.urlopen') as backend:
            code, _ = request.do_POST()
        self.assertEqual(code, 400)
        backend.assert_not_called(); ledger.reserve.assert_not_called(); monitor.admit.assert_not_called()
