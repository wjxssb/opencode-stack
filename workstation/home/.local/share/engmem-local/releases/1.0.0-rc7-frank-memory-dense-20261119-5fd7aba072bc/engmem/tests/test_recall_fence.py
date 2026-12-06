"""Recall fence (2026-10-20): owner reads end with the recall, a settled denial needs no owner read, other sessions'
sources are fenced by one batched probe against capture's committed probe, a capture race keeps the committed CURRENT
snapshot, and the memory gate re-checks a model catalog that missed."""
import threading
import unittest
from unittest.mock import Mock, patch

from engmem import bridge as B
from engmem import config as C
from engmem.bridge import Bridge
from engmem.coordinator import _probe_digest, _probe_row
from engmem.scope import resolve
from engmem.sources.owner import OwnerExportError
from engmem.tests import test_coordinator as TC


class CaptureRaceKeepsTheCommit(unittest.TestCase):
    # The coordinator fixture without its tests (a subclass would run them again here).
    setUp, add, sync = TC.CoordinatorBoundary.setUp, TC.CoordinatorBoundary.add, TC.CoordinatorBoundary.sync

    def test_a_race_after_a_commit_keeps_the_committed_snapshot_and_cursor(self):
        self.add('msg_user', 'user', {'text': 'Remember port 19357'}, 1)
        self.assertEqual(self.sync()['state'], 'CURRENT')
        committed = self.store.admission('ses_test'); cursor, _ = self.store.stream('owner:ses_test')
        self.add('msg_next', 'user', {'text': 'And the next turn'}, 2)
        self.reader.change = lambda value: value['watermark'].update(frames_sha256='e' * 64)
        result = self.sync()
        self.assertEqual((result['state'], result['reason'], result['path']), ('LAGGING', 'owner_changed_during_capture', 'raced'))
        self.assertEqual(self.store.admission('ses_test'), committed)  # still the CURRENT commit, untouched
        self.assertEqual(self.store.stream('owner:ses_test')[0], cursor)
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE state='open'")[0][0], 0)
        self.assertEqual(self.sync()['state'], 'CURRENT')
        self.assertEqual(self.store.stream('owner:ses_test')[0]['journal_revision'], 2)

    def test_a_race_without_a_commit_is_still_lagging(self):
        self.add('msg_user', 'user', {'text': 'Remember exact owner revision'}, 1)
        self.reader.change = lambda value: value['watermark'].update(frames_sha256='e' * 64)
        self.assertEqual(self.sync()['state'], 'LAGGING')
        self.assertEqual(self.store.admission('ses_test')['state'], 'LAGGING')
        self.assertEqual(self.store.stream('owner:ses_test')[0], None)

    def test_a_race_after_a_scope_change_does_not_keep_the_commit(self):
        self.add('msg_user', 'user', {'text': 'Remember port 19357'}, 1)
        self.assertEqual(self.sync()['state'], 'CURRENT')
        other = resolve('test-account', self.root / 'elsewhere', git=False)
        self.assertFalse(self.coordinator._commit_still_current('ses_test', other))
        self.assertTrue(self.coordinator._commit_still_current('ses_test', self.scope))

    def test_the_commit_stores_the_probe_read_before_its_snapshot(self):
        self.add('msg_user', 'user', {'text': 'Remember port 19357'}, 1)
        expected = self.reader.probe(['ses_test'])
        self.assertEqual(self.sync()['state'], 'CURRENT')
        _, state = self.store.stream('owner:ses_test')
        self.assertEqual(state, {'epoch_id': self.receipt['epoch_id'], 'owner_probe': expected, 'ancestors': []})


def probe_item(sid, head='h1'):
    return {'session_id': sid, 'scope_current': True, 'head': head, 'event_seq': 3, 'frames': 2,
            'session': {'id': sid, 'directory': '/tmp'}, 'messages': {'count': 4, 'max_seq': 4, 'max_time_updated': 9, 'sum_bytes': 99}}


class SourceFence(unittest.TestCase):
    def setUp(self):
        self.scope = resolve('component-account', '/tmp', git=False)
        self.bridge = Bridge.__new__(Bridge)
        self.bridge.epoch = {'epoch_id': 'component-epoch'}
        self.owner = Mock(); self.owner.remote = True; self.owner._remote_lock = threading.RLock()
        self.owner.owner_id = 'owner_component'; self.owner._check = Mock()
        self.items = {sid: probe_item(sid) for sid in ('ses_a', 'ses_b', 'ses_c')}
        self.owner._request = Mock(side_effect=lambda path, body: (
            {'schema': 'opencode-owner-probe/v1', 'owner': {}, 'sessions': [self.items[s] for s in body['session_ids']]}, 1))
        self.bridge.owner = self.owner
        self.admissions = {sid: {'state': 'CURRENT', 'privacy_epoch': 2, 'trust_epoch_id': 'component-epoch',
                                 'scope': self.scope.as_dict(), 'updated_at': 100.0} for sid in self.items}
        self.states = {sid: {'epoch_id': 'component-epoch', 'ancestors': [],
                             'owner_probe': _probe_digest([_probe_row(item)])} for sid, item in self.items.items()}
        self.tombstone = [None]
        store = Mock()
        store.admission.side_effect = lambda sid: self.admissions.get(sid)
        store.stream.side_effect = lambda sid: ({'journal_revision': 3}, self.states.get(sid[len('owner:'):], {}))
        store.newest_tombstone.side_effect = lambda group: self.tombstone[0]
        self.bridge.store = store

    def fence(self, sids=('ses_a', 'ses_b', 'ses_c')):
        return self.bridge._unchanged_sources(set(sids), self.scope)

    def test_unchanged_sessions_are_fenced_with_one_request(self):
        self.assertEqual(self.fence(), {'ses_a', 'ses_b', 'ses_c'})
        self.assertEqual(self.owner._request.call_count, 1)
        self.assertEqual(self.owner._request.call_args.args[1]['session_ids'], ['ses_a', 'ses_b', 'ses_c'])
        self.owner._check.assert_called_once()

    def test_sources_require_their_own_fresh_filesystem_scope(self):
        self.items['ses_a']['scope_current'] = False
        self.items['ses_b'].pop('scope_current')
        self.assertEqual(self.fence(), {'ses_c'})

    def test_any_owner_change_or_unproven_state_keeps_the_exact_proof(self):
        self.items['ses_a'] = probe_item('ses_a', head='h2')               # owner moved since the commit
        self.states['ses_b']['ancestors'] = ['ses_parent']                  # parent absent from the authenticated batch
        self.admissions['ses_c'] = {**self.admissions['ses_c'], 'state': 'LAGGING'}
        self.assertEqual(self.fence(), set())
        self.assertEqual(self.owner._request.call_args.args[1]['session_ids'], ['ses_a', 'ses_b', 'ses_parent'])

    def test_scope_epoch_probe_and_tombstones_must_all_match(self):
        self.admissions['ses_a'] = {**self.admissions['ses_a'], 'scope': {**self.scope.as_dict(), 'branch': 'other'}}
        self.states['ses_b']['epoch_id'] = 'old-epoch'
        del self.states['ses_c']['owner_probe']                             # committed before this release
        self.assertEqual(self.fence(), set()); self.owner._request.assert_not_called()
        self.setUp(); self.tombstone[0] = 150.0                             # a tombstone newer than the commits
        self.assertEqual(self.fence(), set())
        self.setUp(); self.tombstone[0] = 50.0
        self.assertEqual(self.fence(), {'ses_a', 'ses_b', 'ses_c'})

    def test_a_failed_probe_or_identity_check_fences_nothing(self):
        self.owner._request.side_effect = OwnerExportError('remote_owner_unavailable')
        self.assertEqual(self.fence(), set())
        self.setUp(); self.owner._check.side_effect = OwnerExportError('remote_owner_identity_changed_requalification_required')
        self.assertEqual(self.fence(), set())
        self.setUp(); self.owner._request.side_effect = lambda path, body: ({'schema': 'other'}, 1)
        self.assertEqual(self.fence(), set())

    def test_no_remote_owner_or_epoch_means_no_fence(self):
        self.owner.remote = False
        self.assertEqual(self.fence(), set())
        self.owner.remote = True; self.bridge.epoch = None
        self.assertEqual(self.fence(), set())
        self.bridge.epoch = {'epoch_id': 'component-epoch'}
        self.assertEqual(self.fence(['not a session id']), set())
        self.owner._request.assert_not_called()


class OwnerReadsEndWithTheRecall(unittest.TestCase):
    def setUp(self):
        self.owner = Mock(); self.calls = []
        self.owner._request = lambda path, body=None, *, timeout=None: self.calls.append(timeout) or ({}, 0)
        B.bound_owner_reads(self.owner)
        self.addCleanup(lambda: setattr(B._recall_deadline, 'at', None))

    def test_a_read_gets_at_most_the_remaining_time_and_none_after_the_deadline(self):
        with patch('engmem.bridge.time.monotonic', return_value=10.0):
            B._recall_deadline.at = None; self.owner._request('/p')
            B._recall_deadline.at = 10.4; self.owner._request('/p'); self.owner._request('/p', timeout=0.1)
            B._recall_deadline.at = 10.0
            with self.assertRaises(TimeoutError):
                self.owner._request('/p')
        self.assertEqual(len(self.calls), 3)
        self.assertIsNone(self.calls[0])
        self.assertAlmostEqual(self.calls[1], 0.4); self.assertAlmostEqual(self.calls[2], 0.1)

    def test_a_reader_without_requests_is_unchanged(self):
        reader = object()
        self.assertIs(B.bound_owner_reads(reader), reader)


class BridgeRecallFence(unittest.TestCase):
    """Fake owner/router/clock, as test_recall_pipelining.BridgePrestartAndWake: wiring only."""
    def setUp(self):
        self.now = [0.0]; self.scope = resolve('component-account', '/tmp', git=False)
        self.bridge = Bridge.__new__(Bridge); self.bridge.cfg = C.load('/absent-component-config')
        self.bridge.cfg['retrieval']['auto_recall_directories'] = ['/tmp']
        self.bridge.refresh_config = lambda: None; self.bridge.api = Mock()
        self.bridge.api.session.return_value = {'location': {'directory': '/tmp'}}
        self.bridge.epoch = {'epoch_id': 'component-epoch', 'privacy_policy': 'engmem-privacy/2'}
        self.bridge.store = Mock(); self.bridge.store.admission.return_value = {'state': 'CURRENT'}
        self.bridge.router = Mock(); self.bridge.router.prestart_code.return_value = None
        self.bridge.router.frame.return_value = ({'status': 'available', 'current_code_context': [],
                                                  'sources': [{'session': 'ses_other'}, {'session': 'ses_component'}]}, {})
        self.bridge._scope = Mock(return_value=self.scope)
        self.current = {'allowed': True, 'owner_revision': 'b' * 64, 'state': 'CURRENT'}
        self.bridge._proof = Mock(return_value=self.current)
        self.bridge._unchanged_sources = Mock(return_value=set())
        self.body = {'session_id': 'ses_component', 'directory': '/tmp', 'query': 'generateID callers', 'mode': 'auto'}

    def call(self):
        with patch('engmem.bridge.time.monotonic', side_effect=lambda: self.now[0]), \
                patch('engmem.bridge.time.sleep', side_effect=lambda s: self.now.__setitem__(0, self.now[0] + max(s, .025))), \
                patch('engmem.wake.send'):
            frame, _ = self.bridge.recall(self.body)
        self.assertIsNone(getattr(B._recall_deadline, 'at', None))  # the deadline never outlives its recall
        return frame

    def test_a_settled_denial_answers_without_an_owner_read(self):
        for state in ('GAP', 'QUARANTINED', 'UNAVAILABLE'):
            self.bridge.store.admission.return_value = {'state': state, 'reason': 'owner_scope_unavailable'}
            frame = self.call()
            self.assertEqual((frame['status'], frame['reason'], frame['admission_state']),
                             ('unavailable', 'owner_scope_unavailable', state))
            self.assertEqual(frame['binding'], {'session_id': 'ses_component', 'directory': '/tmp'})
        self.bridge._scope.assert_not_called(); self.bridge._proof.assert_not_called()
        self.bridge.router.frame.assert_not_called()

    def test_lagging_or_uncaptured_sessions_keep_the_full_path(self):
        for captured in ({'state': 'LAGGING', 'reason': 'owner_changed_during_capture'}, None, {'state': 'CURRENT'}):
            self.bridge.store.admission.return_value = captured
            self.assertEqual(self.call()['status'], 'available')
        self.assertEqual(self.bridge._scope.call_count, 6)  # lineage resolution and the final check, each time

    def test_fenced_sources_skip_the_exact_proof_and_others_keep_it(self):
        self.bridge._unchanged_sources.return_value = {'ses_other'}
        self.assertEqual(self.call()['status'], 'available')
        self.assertEqual(self.bridge._unchanged_sources.call_args.args[0], {'ses_other'})
        self.assertNotIn('ses_other', [c.args[0] for c in self.bridge._proof.call_args_list])
        self.bridge._proof.reset_mock(); self.bridge._unchanged_sources.return_value = set()
        self.assertEqual(self.call()['status'], 'available')
        self.assertEqual([c.args[0] for c in self.bridge._proof.call_args_list].count('ses_other'), 1)

    def test_a_scope_read_cut_by_the_deadline_reports_the_deadline(self):
        def slow(*a):
            self.now[0] += 2.0
            raise OwnerExportError('remote_owner_read_deadline')
        self.bridge._scope.side_effect = slow
        frame = self.call()
        self.assertEqual(frame['reason'], 'recall_deadline')
        self.bridge._scope.side_effect = OwnerExportError('remote_owner_scope_unavailable')
        self.assertEqual(self.call()['reason'], 'owner_scope_unavailable')


class FinalFenceOrder(unittest.TestCase):
    setUp, call = BridgeRecallFence.setUp, BridgeRecallFence.call

    def test_the_final_scope_is_observed_before_the_owner_recheck_and_still_withdraws(self):
        order = []
        self.bridge._scope = Mock(side_effect=lambda *a: order.append('scope') or self.scope)
        self.bridge._proof = Mock(side_effect=lambda *a: order.append('proof:' + a[0]) or self.current)
        self.assertEqual(self.call()['status'], 'available')
        # lineage scope, admission proof, retrieval, then: final scope first, the exact proof after it
        self.assertEqual(order[:2], ['scope', 'proof:ses_component'])
        self.assertEqual(order[2:4], ['scope', 'proof:ses_component'])
        moved = resolve('component-account', '/tmp/other', git=False)
        scopes = [self.scope, moved]
        self.bridge._scope = Mock(side_effect=lambda *a: scopes.pop(0))
        with self.assertRaises(PermissionError):
            self.call()


class CutReadsWarmInTheBackground(unittest.TestCase):
    setUp, call = BridgeRecallFence.setUp, BridgeRecallFence.call

    def test_a_scope_read_cut_by_the_deadline_is_finished_outside_the_recall(self):
        done = threading.Event(); seen = []
        def scope(directory, sid):
            if threading.current_thread().name == 'owner-scope-warm':
                seen.append((sid, getattr(B._recall_deadline, 'at', None))); done.set(); return self.scope
            self.now[0] += 2.0
            raise OwnerExportError('remote_owner_read_deadline')
        self.bridge._scope = Mock(side_effect=scope)
        self.assertEqual(self.call()['reason'], 'recall_deadline')
        self.assertTrue(done.wait(5))
        self.assertEqual(seen[0][0], 'ses_component')
        self.assertAlmostEqual(seen[0][1], self.now[0] + 90)  # independent, finite cold-read budget

    def test_background_budget_covers_the_whole_read_and_restores_context_on_failure(self):
        class InlineThread:
            def __init__(self, target, **_): self.target = target
            def start(self): self.target()
        observed = []
        def scope(*args):
            observed.append(B._recall_deadline.at - self.now[0])
            self.now[0] += 91
            owner = type('Owner', (), {'_request': Mock()})()
            B.bound_owner_reads(owner)
            with self.assertRaises(TimeoutError): owner._request('/api/experimental/owner/identity')
            raise OwnerExportError('cold_read_expired')
        self.bridge._scope = Mock(side_effect=scope)
        previous = self.now[0] + .1; B._recall_deadline.at = previous
        with patch.object(B.threading, 'Thread', InlineThread), patch.object(B.time, 'monotonic', side_effect=lambda: self.now[0]):
            self.bridge._warm_later('ses_component', '/tmp')
        self.assertEqual(observed, [90])
        self.assertEqual(B._recall_deadline.at, previous)
        self.assertIsNone(self.bridge._warming)
        B._recall_deadline.at = None

    def test_one_warm_read_at_a_time_and_none_for_a_plain_scope_failure(self):
        gate = threading.Event(); started = []
        def scope(directory, sid):
            if threading.current_thread().name == 'owner-scope-warm':
                started.append(sid); gate.wait(5); return self.scope
            self.now[0] += 2.0
            raise OwnerExportError('remote_owner_read_deadline')
        self.bridge._scope = Mock(side_effect=scope)
        self.call(); self.call()
        for _ in range(100):
            if started: break
            threading.Event().wait(.01)
        self.assertEqual(started, ['ses_component'])  # the second cut read found one already warming
        gate.set()
        self.bridge._scope = Mock(side_effect=OwnerExportError('remote_owner_scope_unavailable'))
        for _ in range(100):
            if not self.bridge.__dict__.get('_warming'): break
            threading.Event().wait(.01)
        self.assertEqual(self.call()['reason'], 'owner_scope_unavailable')
        self.assertIsNone(self.bridge.__dict__.get('_warming'))


class AssemblyReserve(unittest.TestCase):
    """The provider wait leaves the measured assembly time before the deadline (retrieval.Router.frame)."""
    def setUp(self):
        from engmem.tests import test_recall_pipelining as P
        self.fixture = P.RouterPrestart(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.router = self.fixture.router
        self.router.store.q.return_value = []
        # Token counts do not matter here; the packaged tokenizers are environmental in this suite (baseline errors).
        self.router.counter = Mock(); self.router.counter.family_for.return_value = ('component', False)
        self.router.counter.count.side_effect = lambda text, family: len(text) // 4

    def test_the_measured_cost_until_eight_frames_then_the_90th_percentile(self):
        # 2026-10-20: reserving nothing before eight samples let the provider wait take the whole budget, so a tier
        # whose assemblies were all cut never got samples (t3 lost every history result to recall_deadline).
        from engmem.retrieval import MEASURED_ASSEMBLY_S
        self.assertEqual(self.router._assembly_reserve('t1'), MEASURED_ASSEMBLY_S)
        for ms in (100, 120, 140, 160, 180, 200, 220):
            self.router._record_assembly(ms / 1000, 't1')
        self.assertEqual(self.router._assembly_reserve('t1'), MEASURED_ASSEMBLY_S)
        self.router._record_assembly(0.9, 't1')                # eight samples: p90 is the largest of eight
        self.assertAlmostEqual(self.router._assembly_reserve('t1'), 0.9)
        for _ in range(64):
            self.router._record_assembly(0.25, 't1')           # a bounded window: old outliers age out
        self.assertAlmostEqual(self.router._assembly_reserve('t1'), 0.25)

    def test_an_assembly_the_deadline_cuts_raises_the_reserve(self):
        # 2026-10-20: t3 learned 3 ms from its empty frames while every frame with history results was cut.
        import time as T
        from engmem import retrieval as R
        for _ in range(8):
            self.router._record_assembly(0.003, 't3')
        self.assertAlmostEqual(self.router._assembly_reserve('t3'), 0.003)
        def cut(*a, **k):
            R._assembly_local.started = (T.monotonic() - 0.2, 't3')
            raise TimeoutError('recall_deadline')
        with patch.object(self.router, '_frame', side_effect=cut):
            with self.assertRaises(TimeoutError):
                self.router.frame(None, 'q')
        self.assertGreaterEqual(self.router._assembly_reserve('t3'), 0.2 + R.MEASURED_ASSEMBLY_S - 0.01)
        self.assertIsNone(R._assembly_local.started)

    def test_a_deadline_before_assembly_records_nothing(self):
        from engmem import retrieval as R
        with patch.object(self.router, '_frame', side_effect=TimeoutError('recall_deadline')):
            with self.assertRaises(TimeoutError):
                self.router.frame(None, 'q')
        self.assertEqual((self.router.__dict__.get('_assembly_s') or {}).get('t3'), None)

    def test_code_left_out_of_automatic_recall_by_configuration_is_not_a_failure(self):
        self.router.r = {**self.router.r, 'auto_code_deadline_seconds': 0}
        self.router.code = Mock()
        self.assertIsNone(self.router.prestart_code(self.fixture.scope, 'generateID callers', mode='auto', code_root='/tmp'))
        frame, _ = self.router.frame(self.fixture.scope, 'generateID callers', mode='auto', code_root='/tmp')
        self.assertIn('code_not_in_automatic_recall', frame['warnings'])
        self.assertNotIn(frame['status'], ('partial', 'unavailable'))  # empty or available: nothing failed
        self.router.code.context.assert_not_called()

    def test_each_tier_has_its_own_reserve(self):
        for _ in range(10):
            self.router._record_assembly(0.4, 't3')            # large manual frames
            self.router._record_assembly(0.05, 't1')           # small automatic frames
        self.assertAlmostEqual(self.router._assembly_reserve('t1'), 0.05)
        self.assertAlmostEqual(self.router._assembly_reserve('t3'), 0.4)
        self.assertAlmostEqual(self.router._assembly_reserve('t2'), 0.4)  # unmeasured: the other tiers' 90th percentile

    def test_the_provider_wait_ends_the_reserve_before_the_deadline(self):
        import time as T
        query = 'generateID callers'
        tier = self.router.plan(query, 'auto')[2]
        for _ in range(10):
            self.router._record_assembly(0.3, tier)
        waits = []
        def fake_wait(tasks, timeout=None):
            waits.append(timeout); return set(tasks), set()
        with patch('engmem.retrieval.wait', side_effect=fake_wait):
            self.router.frame(self.fixture.scope, query, mode='auto', code_root=str(self.fixture.root),
                              provider_budget_s=5, deadline=T.monotonic() + 1.0)
        self.assertEqual(len(waits), 1)
        self.assertLess(waits[0], 0.71); self.assertGreater(waits[0], 0.5)

    def test_a_completed_frame_records_its_assembly(self):
        tier = self.router.plan('generateID callers', 'auto')[2]
        self.router.frame(self.fixture.scope, 'generateID callers', mode='auto', code_root=str(self.fixture.root))
        self.assertEqual(len(self.router._assembly_s[tier]), 1)
        self.assertGreaterEqual(self.router._assembly_s[tier][-1], 0)


class GateCatalogMiss(unittest.TestCase):
    def setUp(self):
        from engmem.llmgate import OpenCode
        self.oc = OpenCode({'registry': '/absent', 'catalog_directory': '/absent', 'catalog_seconds': 30})
        self.catalogs = []; self.now = [100.0]
        def fetch():
            self.oc.cached = (self.now[0], self.catalogs.pop(0))
        self.oc._fetch = fetch

    def model(self):
        with patch('engmem.llmgate.time.monotonic', side_effect=lambda: self.now[0]):
            return self.oc.model('local-qwen-auto', 'flash')

    def test_a_partial_catalog_is_read_again_a_second_later_not_after_the_ttl(self):
        full = {('local-qwen-auto', 'flash'): {'id': 'flash'}}
        self.catalogs = [{}, full]
        self.assertIsNone(self.model())          # the cold Location's catalog
        self.now[0] += 0.5; self.assertIsNone(self.model()); self.assertEqual(len(self.catalogs), 1)
        self.now[0] += 0.6; self.assertEqual(self.model(), {'id': 'flash'}); self.assertEqual(self.catalogs, [])
        self.now[0] += 10; self.assertEqual(self.model(), {'id': 'flash'})  # a found model keeps the TTL

    def test_a_found_model_never_triggers_a_reread(self):
        self.catalogs = [{('local-qwen-auto', 'flash'): {'id': 'flash'}}]
        for _ in range(5):
            self.assertEqual(self.model(), {'id': 'flash'}); self.now[0] += 1
        self.assertIsNone(self.oc.recheck_at)

    def test_a_model_that_is_really_absent_stays_rejected_at_one_read_per_second(self):
        self.catalogs = [{}, {}, {}]
        self.assertIsNone(self.model())
        self.now[0] += 0.3; self.assertIsNone(self.model()); self.assertEqual(len(self.catalogs), 2)
        self.now[0] += 1.0; self.assertIsNone(self.model()); self.assertEqual(len(self.catalogs), 1)


if __name__ == '__main__':
    unittest.main()
