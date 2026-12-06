"""Recall pipelining (2026-10-19): the code provider starts during the admission wait, its result is used only after
admission, routed and validated exactly as before; a LAGGING session wakes capture."""
import copy
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from engmem import config as C
from engmem.bridge import Bridge
from engmem.retrieval import Router
from engmem.scope import resolve
from engmem.tokens import TokenCounter


class RouterPrestart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.cfg = C.load(self.root / 'absent-config.json')
        self.scope = resolve('component-account', str(self.root), git=False)
        self.store = Mock(); self.store.trusted_epoch.return_value = None
        self.backend = Mock(); self.backend.request.return_value = (200, {'results': []})
        self.counter = TokenCounter(self.cfg['opencode']['tokenizer_config'])
        self.code = Mock()
        self.router = Router(self.cfg, self.store, self.backend, self.counter, code=self.code)
        self.addCleanup(lambda: self.router.pool.shutdown(wait=True, cancel_futures=True))
        self.item = {'root': str(self.root), 'scope': self.scope.as_dict(), 'freshness': 'current',
                     'dependency_manifest_hash': 'a' * 64, 'definition': {'file': 'src/id.ts', 'line': 24},
                     'callers': [{'file': 'src/use.ts', 'line': 5}]}
        self.refs = [{**self.scope.as_dict(), 'id': 'code:fixture:' + name, 'source_system': 'current_source',
                      'source_record_id': name, 'source_hash': 'd' * 64, 'canonical_session_id': None, 'event_time': None,
                      'evidence_class': 'CURRENT_SOURCE'} for name in ('src/id.ts', 'src/use.ts')]
        self.code.context.return_value = [(self.item, self.refs)]

    def test_prestart_routes_exactly_like_frame(self):
        self.assertIsNone(self.router.prestart_code(self.scope, 'hello there', code_root=str(self.root)))  # no code intent
        self.assertIsNone(self.router.prestart_code(self.scope, 'generateID callers', code_root=None))
        with patch.object(self.router, 'plan', return_value=(True, [], 'excluded', 0)):  # private query
            self.assertIsNone(self.router.prestart_code(self.scope, 'generateID callers', code_root=str(self.root)))
        self.assertIsNone(self.router.prestart_code(self.scope, 'generateID callers', code_root=str(self.root),
                                                    deadline=time.monotonic() - 1))
        self.code.context.assert_not_called()
        handle = self.router.prestart_code(self.scope, 'generateID callers', code_root=str(self.root))
        self.assertIsNotNone(handle); handle['future'].result(timeout=5)
        self.assertEqual(self.code.context.call_count, 1)

    def test_frame_consumes_the_prestarted_provider_and_validates_its_result(self):
        query = 'generateID callers'
        handle = self.router.prestart_code(self.scope, query, code_root=str(self.root))
        handle['future'].result(timeout=5)
        frame, metrics = self.router.frame(self.scope, query, mode='auto', code_root=str(self.root), prestarted=handle)
        self.assertEqual(self.code.context.call_count, 1)  # no second provider call
        self.assertEqual(frame['current_code_context'][0]['definition'], self.item['definition'])
        self.assertIn('prestarted_ms_before_wait', metrics['providers']['code'])
        self.assertEqual(metrics['providers']['code']['state'], 'completed')

    def test_a_prestart_for_another_query_or_root_is_never_used(self):
        handle = self.router.prestart_code(self.scope, 'generateID callers', code_root=str(self.root))
        handle['future'].result(timeout=5)
        self.router.frame(self.scope, 'parseConfig callers', mode='auto', code_root=str(self.root), prestarted=handle)
        self.assertEqual(self.code.context.call_count, 2)
        self.assertEqual(self.code.context.call_args.args[1], 'parseConfig callers')

    def test_an_unverifiable_prestarted_result_is_dropped_like_any_other(self):
        self.code.context.return_value = [({**self.item, 'freshness': 'stale'}, self.refs)]
        handle = self.router.prestart_code(self.scope, 'generateID callers', code_root=str(self.root))
        handle['future'].result(timeout=5)
        frame, _ = self.router.frame(self.scope, 'generateID callers', mode='auto', code_root=str(self.root), prestarted=handle)
        self.assertEqual(frame['current_code_context'], [])
        self.assertIn('code_unavailable:unverified_source_scope', frame['warnings'])


class BridgePrestartAndWake(unittest.TestCase):
    """Fake owner/router/clock, as BridgeWholeRequestBudget: wiring only, no production calls."""
    def setUp(self):
        self.now = [0.0]; self.scope = resolve('component-account', '/tmp', git=False)
        self.bridge = Bridge.__new__(Bridge); self.bridge.cfg = C.load('/absent-component-config')
        self.bridge.cfg['retrieval']['auto_recall_directories'] = ['/tmp']
        self.bridge.refresh_config = lambda: None; self.bridge.api = Mock()
        self.bridge.api.session.return_value = {'location': {'directory': '/tmp'}}
        self.bridge.epoch = {'epoch_id': 'component-epoch', 'privacy_policy': 'engmem-privacy/2'}
        self.bridge.store = Mock(); self.bridge.store.admission.return_value = {'state': 'CURRENT'}
        self.bridge.router = Mock(); self.bridge.router.prestart_code.return_value = {'handle': 1}
        self.bridge.router.frame.return_value = ({'status': 'available', 'sources': [], 'current_code_context': []}, {})
        self.body = {'session_id': 'ses_component', 'directory': '/tmp', 'query': 'generateID callers', 'mode': 'auto'}
        self.lagging = {'allowed': False, 'state': 'LAGGING', 'reason': 'owner_revision_not_captured'}
        self.current = {'allowed': True, 'owner_revision': 'b' * 64, 'state': 'CURRENT'}

    def call(self):
        with patch('engmem.bridge.time.monotonic', side_effect=lambda: self.now[0]), \
                patch('engmem.bridge.time.sleep', side_effect=lambda s: self.now.__setitem__(0, self.now[0] + max(s, .025))), \
                patch('engmem.bridge.resolve', return_value=self.scope), patch('engmem.wake.send') as send:
            frame, _ = self.bridge.recall(self.body)
        return frame, send

    def test_lagging_behind_an_admitted_revision_prestarts_and_wakes_capture(self):
        proofs = [self.lagging, self.lagging, self.current, self.current]
        self.bridge._proof = Mock(side_effect=lambda *a: proofs.pop(0) if len(proofs) > 1 else proofs[0])
        frame, send = self.call()
        self.assertEqual(frame['status'], 'available')
        self.bridge.router.prestart_code.assert_called_once()
        self.assertEqual(self.bridge.router.frame.call_args.kwargs['prestarted'], {'handle': 1})
        send.assert_called_once(); self.assertEqual(send.call_args.args[1], 'ses_component')

    def test_no_prestart_without_an_admitted_revision_or_outside_auto(self):
        self.bridge.store.admission.return_value = None  # never captured: LAGGING without a verified scope
        self.bridge._proof = Mock(return_value=self.lagging)
        frame, send = self.call()
        self.assertEqual(frame['reason'], 'owner_revision_not_captured')
        self.bridge.router.prestart_code.assert_not_called(); self.bridge.router.frame.assert_not_called()
        send.assert_called_once()  # capture is still asked to catch up
        self.bridge._proof = Mock(return_value={'allowed': False, 'state': 'GAP', 'reason': 'owner_capture_gap'})
        frame, send = self.call()
        self.bridge.router.prestart_code.assert_not_called(); send.assert_not_called()
        self.bridge._proof = Mock(return_value=self.current); self.body['mode'] = 'manual'
        self.call()
        self.bridge.router.prestart_code.assert_not_called()

    def test_an_admission_that_never_arrives_discards_the_prestart(self):
        self.bridge._proof = Mock(return_value=self.lagging)
        frame, _ = self.call()
        self.assertEqual(frame['status'], 'unavailable'); self.assertEqual(frame['reason'], 'owner_revision_not_captured')
        self.bridge.router.prestart_code.assert_called_once(); self.bridge.router.frame.assert_not_called()


if __name__ == '__main__':
    unittest.main()
