"""Hosted (cloud-openai) backend mode: no network, in-memory handler and fake backend."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engmem.llmgate import CloudLaneMonitor, Ledger, make_handler, prepare_payload

ROOT = Path(__file__).resolve().parents[1]
TOKENIZER = Path('/home/frank/.local/share/opencode/tokenizers/glm-5.3/tokenizer.json')
CFG = {'backend_kind': 'cloud-openai', 'backend': 'https://api.example.invalid/v4', 'model': 'glm-fixture',
       'max_tokens': 64, 'max_prompt_tokens': 12000, 'hold_seconds': 0, 'quiet_seconds': 0,
       'tokenizer': {'path': str(TOKENIZER), 'sha256': hashlib.sha256(TOKENIZER.read_bytes()).hexdigest() if TOKENIZER.exists() else ''}}
SCHEMA = {'type': 'object', 'properties': {'facts': {'type': 'array'}}, 'required': ['facts']}
PAYLOAD = {'messages': [{'role': 'user', 'content': 'extract'}], 'max_tokens': 32,
           'response_format': {'type': 'json_schema', 'json_schema': {'name': 'x', 'schema': SCHEMA}}}


@unittest.skipUnless(TOKENIZER.exists(), 'pinned GLM tokenizer not installed')
class CloudGate(unittest.TestCase):
    def setUp(self):
        root = ROOT/'state/tests-gate'; root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root); self.ledger = Ledger(Path(self.temp.name)/'ledger.jsonl', 100_000)

    def tearDown(self): self.temp.cleanup()

    def invoke(self, backend):
        monitor = CloudLaneMonitor(CFG); stats = {k: 0 for k in ('completed', 'rejected_busy', 'rejected_budget', 'rejected_concurrency', 'backend_errors')}
        H = make_handler(CFG, 'local-key', monitor, self.ledger, stats, None, 'provider-secret')
        h = H.__new__(H); h.path = '/v1/chat/completions'; raw = json.dumps(PAYLOAD).encode()
        h.headers = {'Authorization': 'Bearer local-key', 'Content-Length': str(len(raw))}
        h.rfile = io.BytesIO(raw); h.connection = None; h.reply = lambda code, body: (code, body)
        with patch('engmem.llmgate.urllib.request.urlopen', side_effect=backend):
            return h.do_POST(), stats, monitor

    def test_payload_translates_schema_and_reserves_conservative_prompt(self):
        raw, cap, reserved = prepare_payload(PAYLOAD, CFG)
        sent = json.loads(raw)
        self.assertEqual(sent['response_format'], {'type': 'json_object'})
        self.assertIn(json.dumps(SCHEMA, sort_keys=True, separators=(',', ':')), sent['messages'][0]['content'])
        self.assertNotIn('chat_template_kwargs', sent)
        # Only SDK-valid keys may appear in the normalized payload a job grant returns.
        self.assertFalse({'thinking', 'reasoning_effort'} & set(sent))
        self.assertEqual((cap, reserved), (32, 12032))

    def test_prompt_estimate_limit_enforced(self):
        big = {'messages': [{'role': 'user', 'content': 'word ' * 20000}], 'max_tokens': 8}
        with self.assertRaisesRegex(ValueError, 'prompt_token_limit'):prepare_payload(big, CFG)

    def test_dispatch_uses_provider_credential_route_and_verifies_model(self):
        seen = {}
        def backend(request, timeout):
            seen.update(url=request.full_url, auth=request.get_header('Authorization'))
            self.assertEqual(json.loads(request.data)['thinking'], {'type': 'enabled', 'clear_thinking': True})
            return io.BytesIO(json.dumps({'model': 'glm-fixture', 'choices': [{'finish_reason': 'stop', 'message': {'content': '{"facts":[]}'}}],
                                          'usage': {'prompt_tokens': 900, 'completion_tokens': 10, 'total_tokens': 910}}).encode())
        (code, _), stats, monitor = self.invoke(backend)
        self.assertEqual((code, stats['completed']), (200, 1))
        self.assertEqual(seen, {'url': 'https://api.example.invalid/v4/chat/completions', 'auth': 'Bearer provider-secret'})
        self.assertFalse(monitor.ours_inflight)

    def test_wrong_response_model_is_unverified_and_fully_charged(self):
        def backend(request, timeout):
            return io.BytesIO(json.dumps({'model': 'other', 'choices': [{'message': {'content': '{}'}}],
                                          'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}}).encode())
        (code, _), stats, _ = self.invoke(backend)
        self.assertEqual((code, stats['backend_errors']), (503, 1))
        self.assertEqual(100_000 - self.ledger.remaining(), 12032)

    def test_own_lane_spacing(self):
        monitor = CloudLaneMonitor({**CFG, 'quiet_seconds': 30})
        self.assertTrue(monitor.admit(30)); self.assertFalse(monitor.admit(30))
        monitor.finish(); self.assertFalse(monitor.admit(30))


if __name__ == '__main__':unittest.main()
