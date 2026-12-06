"""Recall-deadline repair (2026-10-20): a heavy task tree reads on its own owner reader, so its long background warm
read never starves other recalls of the reader lock, and the fold cache evicts the least recently used session.

Live evidence before: 45 of 54 lineage_resolution deadlines in a 72-recall benchmark waited for the reader lock while a
background warm read held it (24-46 s at the moment of the cut); scope reads of 15 KB sessions took 24 ms in a separate
process and hit the 1.4 s deadline in the bridge.
"""
import threading
import time
import unittest
import unittest.mock

from engmem import bridge as B
from engmem.recall_trace import RecallTrace, active
from engmem.sources.owner import JOURNAL_CACHE_BYTES, OwnerSnapshotReader


class Owner:
    """An owner reader whose requests take `delay` seconds each, guarded by the reader lock like the remote reader."""
    def __init__(self, delay):
        self.delay, self.calls = delay, []
        self._remote_lock = threading.RLock()

    def _request(self, path, body=None, *, timeout=None):
        self.calls.append((threading.current_thread().name, path))
        time.sleep(self.delay)
        return {}, 0

    def read(self, pages):
        with self._remote_lock:
            for i in range(pages):
                self._request(f'/page/{i}')


def warm(owner, pages, result):
    def run():
        B._recall_deadline.at = time.monotonic() + 90
        try:
            owner.read(pages); result.append('ok')
        except Exception as exc:
            result.append(type(exc).__name__ + ':' + str(exc))
        finally:
            B._recall_deadline.at = None
    t = threading.Thread(target=run, name='owner-scope-warm', daemon=True); t.start()
    return t


class Reader(Owner):
    """A remote-like reader: one lock per instance, probe rows naming the parent, snapshots naming the session."""
    remote = True

    def __init__(self, delay, parents, sizes=None):
        super().__init__(delay)
        self.parents, self._journal_cache, self.owner_id = parents, {}, 'owner'
        self.sizes, self.probes = sizes or {}, 0

    def _probe_rows(self, ids):
        self.probes += 1
        return [{'session_id': i, 'session': {'id': i, 'directory': '/w', 'parent_id': self.parents.get(i)},
                 'messages': {'sum_bytes': self.sizes.get(i, 1000)}} for i in ids]

    def snapshot(self, sid, consumer=None):
        self.read(1)
        return {'session': {'id': sid, 'parent_id': self.parents.get(sid)}}

    def scope_snapshot(self, account, directory, sid):
        return 'scope', self.snapshot(sid)

    def _cached_fold(self, sid, key=None):
        return self._journal_cache.get(sid)


class HeavyTreesUseTheirOwnReader(unittest.TestCase):
    def setUp(self):
        self.parents = {'ses_child': 'ses_big', 'ses_grandchild': 'ses_child'}
        self.sizes = {'ses_big': 7_000_000}
        self.made = []
        def make():
            r = B.bound_owner_reads(Reader(0.05, self.parents, self.sizes)); self.made.append(r); return r
        self.owner = B.SessionAffineOwner(make(), make)
        self.primary = self.made[0]

    def recall(self, sid, budget=1.4):
        trace = RecallTrace('auto')
        B._recall_deadline.at = time.monotonic() + budget
        started = time.monotonic()
        try:
            with active(trace):
                self.owner.scope_snapshot('acct', '/w', sid)
            return 'ok', time.monotonic() - started, trace
        except TimeoutError as exc:
            return str(exc), time.monotonic() - started, trace
        finally:
            B._recall_deadline.at = None

    def test_a_long_warm_read_of_a_large_session_never_blocks_a_small_one(self):
        heavy = self.owner.reader_for('ses_big')
        self.assertIsNot(heavy, self.primary)
        result = []
        t = warm(heavy, 200, result)  # a 10 s cold read on the heavy reader
        time.sleep(0.12)
        outcome, took, trace = self.recall('ses_small')
        self.assertEqual(outcome, 'ok')
        self.assertLess(took, 0.5)  # before: waited the whole 1.4 s for the warm read
        self.assertLess(trace.attrs['owner_lock_wait_us'], 100_000)
        outcome, took, trace = self.recall('ses_big', budget=0.3)  # the large session itself waits for its warm read
        self.assertEqual((outcome, trace.attrs['lock_holder']), ('remote_owner_lock_deadline', 'warm'))
        t.join(15)
        self.assertEqual(result, ['ok'])  # the warm read finishes: nothing yields it

    def test_a_tree_with_a_large_session_shares_the_second_reader_small_trees_never_do(self):
        heavy = self.owner.reader_for('ses_big')
        self.assertIs(self.owner.reader_for('ses_child'), heavy)  # a subagent of the large session
        self.assertIs(self.owner.reader_for('ses_grandchild'), heavy)
        self.assertIs(self.owner.reader_for('ses_small'), self.primary)
        self.assertIsNone(self.owner._cached_fold('ses_child'))  # its folds are looked up on the same reader
        self.assertEqual(len(self.made), 2)

    def test_an_idle_tree_s_reader_goes_though_nothing_asks_for_another(self):
        forgot = []
        for reader in self.made:
            reader.forget_idle = lambda seconds, reader=reader: forgot.append(reader)
        self.assertEqual(self.recall('ses_big')[0], 'ok')
        heavy = self.made[-1]
        heavy.forget_idle = lambda seconds, reader=heavy: forgot.append(reader)
        self.assertIsNot(heavy, self.primary)
        self.owner.sweep()
        self.assertIn(heavy, self.owner._heavy.values())
        self.assertEqual(forgot, [self.primary, heavy])
        used = self.owner.__dict__['_heavy_used']
        used.update({key: at - self.owner.HEAVY_IDLE_S - 1 for key, at in used.items()})
        forgot.clear()
        self.owner.sweep()
        self.assertEqual(self.owner._heavy, {})
        self.assertEqual(forgot, [self.primary])

    def test_sizes_come_from_the_owner_probe_and_are_reused(self):
        self.owner.is_heavy('ses_small'); probes = self.primary.probes
        self.owner.is_heavy('ses_small')
        self.assertEqual(self.primary.probes, probes)  # classified once per CLASSIFY_TTL_S
        self.owner._sizes['ses_small'] = (1000, time.monotonic() - 601)
        self.sizes['ses_small'] = 2_000_000  # it grew
        self.assertTrue(self.owner.is_heavy('ses_small'))

    def test_a_probe_failure_reads_on_the_first_reader(self):
        self.primary._probe_rows = lambda ids: (_ for _ in ()).throw(OSError('owner down'))
        self.assertIs(self.owner.reader_for('ses_big'), self.primary)
        self.assertEqual(len(self.made), 1)

    def test_two_large_trees_never_wait_for_each_other_and_readers_are_bounded(self):
        self.sizes.update({'ses_big2': 5_000_000})
        a, b = self.owner.reader_for('ses_big'), self.owner.reader_for('ses_big2')
        self.assertIsNot(a, b)
        result = []
        t = warm(a, 200, result)  # a long warm read of one large tree
        time.sleep(0.12)
        outcome, took, _ = self.recall('ses_big2')
        self.assertEqual(outcome, 'ok'); self.assertLess(took, 0.5)
        t.join(15)
        for i in range(6):
            self.sizes[f'ses_l{i}'] = 2_000_000; self.owner.reader_for(f'ses_l{i}')
        self.assertEqual(len(self.owner._heavy), B.SessionAffineOwner.HEAVY_READERS)

    def test_a_large_tree_left_idle_gives_its_reader_back(self):
        first = self.owner.reader_for('ses_big')
        self.owner._heavy_used['ses_big'] -= B.SessionAffineOwner.HEAVY_IDLE_S + 1
        self.sizes['ses_other'] = 7_000_000
        self.owner.reader_for('ses_other')
        self.assertNotIn('ses_big', self.owner._heavy)
        self.assertIsNot(self.owner.reader_for('ses_big'), first)

    def test_session_independent_calls_stay_on_the_first_reader_and_parents_are_learned(self):
        self.assertIs(self.owner._remote_lock, self.primary._remote_lock)
        self.assertEqual(self.owner.owner_id, 'owner')
        self.assertEqual(self.owner.session_directory('ses_child'), '/w')
        self.assertEqual(self.owner._parents['ses_child'], 'ses_big')

    def test_a_recall_still_waits_for_another_recall_and_reports_who_held_the_lock(self):
        hold = threading.Event(); release = threading.Event()
        def other():
            trace = RecallTrace('auto')
            B._recall_deadline.at = time.monotonic() + 10
            with active(trace), self.primary._remote_lock:
                hold.set(); release.wait(5)
        t = threading.Thread(target=other, daemon=True); t.start(); hold.wait(5)
        outcome, took, trace = self.recall('ses_small', budget=0.2)
        release.set(); t.join(5)
        self.assertEqual(outcome, 'remote_owner_lock_deadline')  # recalls are not reordered against each other
        self.assertEqual((trace.attrs['deadline_cause'], trace.attrs['lock_holder']), ('owner_lock_wait', 'recall'))


class FoldCacheIsLeastRecentlyUsed(unittest.TestCase):
    class State:
        revision = 0
        def __init__(self, size): self.n = size
        def size(self): return self.n

    def reader(self):
        r = OwnerSnapshotReader.__new__(OwnerSnapshotReader)
        r._fold_used, r._fold_seen, r.read_is_use = {}, {}, True
        r._cache_lock, r._journal_cache = threading.Lock(), {}
        return r

    def test_the_session_read_every_turn_survives_sessions_read_once(self):
        r, third = self.reader(), JOURNAL_CACHE_BYTES // 3
        r._store_fold(('active',), self.State(third))
        r._store_fold(('a',), self.State(third))
        self.assertIsNotNone(r._cached_fold('active'))  # the active session is read again
        r._store_fold(('b',), self.State(third))       # full: one must go
        r._store_fold(('c',), self.State(third))
        self.assertIsNotNone(r._cached_fold('active'))
        self.assertIsNone(r._cached_fold('a'))
        self.assertEqual(r.fold_cache_stats['evicted'], 1)

    def test_a_key_mismatch_is_still_a_miss_and_a_too_large_fold_is_refused_and_counted(self):
        r = self.reader()
        r._store_fold(('s', 'k1'), self.State(10))
        self.assertIsNone(r._cached_fold('s', ('s', 'k2')))
        r._store_fold(('big',), self.State(JOURNAL_CACHE_BYTES + 1))
        self.assertIsNone(r._cached_fold('big'))
        self.assertEqual(r.fold_cache_stats['refused'], 1)


if __name__ == '__main__':
    unittest.main()


class DeterministicScopeFailuresAreNotReread(unittest.TestCase):
    """A session whose scope read fails for its own state does not re-run the owner export while it is unchanged."""
    class Failing(Reader):
        def __init__(self, delay, parents):
            super().__init__(delay, parents)
            self.state, self.exports, self.error = 'v1', 0, 'remote_owner_scope_unavailable'

        def probe(self, ids, *, require_scope=False):
            return f'probe:{ids[0]}:{self.state}'

        def scope_snapshot(self, account, directory, sid):
            from engmem.sources.owner import OwnerExportError
            self.exports += 1
            raise OwnerExportError(self.error)

    def setUp(self):
        self.reader = self.Failing(0, {})
        self.owner = B.SessionAffineOwner(self.reader, lambda: self.Failing(0, {}))

    def scope(self):
        from engmem.sources.owner import OwnerExportError
        with self.assertRaises(OwnerExportError) as raised:
            self.owner.scope_snapshot('acct', '/w', 'ses_gap')
        return str(raised.exception)

    def test_an_unchanged_session_fails_without_another_export_and_a_change_reads_again(self):
        self.assertEqual(self.scope(), 'remote_owner_scope_unavailable')
        self.assertEqual(self.scope(), 'remote_owner_scope_unavailable')
        self.assertEqual(self.reader.exports, 1)  # the second recall used the probe only
        self.reader.state = 'v2'  # the session changed: it is read again
        self.scope()
        self.assertEqual(self.reader.exports, 2)

    def test_timeouts_and_transport_errors_are_never_cached_and_the_entry_expires(self):
        self.reader.error = 'remote_owner_unavailable'
        self.scope(); self.scope()
        self.assertEqual(self.reader.exports, 2)
        self.reader.error = 'remote_owner_scope_unavailable'
        self.scope()
        self.owner._failed['ses_gap'] = (self.owner._failed['ses_gap'][0], time.monotonic() - 601, 'remote_owner_scope_unavailable')
        self.scope()
        self.assertEqual(self.reader.exports, 4)

    def test_a_probe_failure_never_reuses_the_failure(self):
        self.scope()
        self.reader.probe = lambda ids, require_scope=False: None
        self.scope()
        self.assertEqual(self.reader.exports, 2)


class WarmQueue(unittest.TestCase):

    def test_large_cut_sessions_are_warmed_one_after_another(self):
        from engmem.tests.test_recall_fence import BridgeRecallFence
        fx = BridgeRecallFence(); fx.setUp()
        try:
            bridge = fx.bridge
            warmed, gate = [], threading.Event()
            bridge.owner = B.SessionAffineOwner(Reader(0, {}), lambda: Reader(0, {}))
            bridge.owner.__dict__['is_heavy'] = lambda sid: sid != 'ses_small'
            bridge.owner.__dict__['failed_scope'] = lambda sid: 'remote_owner_scope_unavailable' if sid == 'ses_gap' else None
            bridge.owner.__dict__['warm'] = lambda sid: sid == 'ses_warm'
            def scope(directory, sid):
                warmed.append(sid); gate.wait(5); return fx.scope
            bridge._scope = scope
            bridge._warm_later('ses_a', '/w'); bridge._warm_later('ses_b', '/w'); bridge._warm_later('ses_gap', '/w')
            bridge._warm_later('ses_small', '/w'); bridge._warm_later('ses_warm', '/w')
            gate.set()
            for _ in range(200):
                if warmed == ['ses_a', 'ses_b'] and not bridge.__dict__.get('_warming'): break
                time.sleep(.01)
            self.assertEqual(warmed, ['ses_a', 'ses_b'])  # the queued one followed; the failing, the small and the already warm one never warmed
        finally:
            B._recall_deadline.at = None


class StartupWarmIsBounded(unittest.TestCase):
    def test_each_startup_read_is_bounded_and_large_sessions_are_left_to_their_own_recall(self):
        from engmem.tests.test_recall_fence import BridgeRecallFence
        fx = BridgeRecallFence(); fx.setUp()
        bridge = fx.bridge
        import json
        rows = [('ses_big', json.dumps(fx.scope.as_dict())), ('ses_small', json.dumps(fx.scope.as_dict()))]
        bridge.store = type('S', (), {'q': lambda self, *a: rows})()
        seen = []
        rows.insert(1, ('ses_slow', rows[0][1]))
        class O(B.SessionAffineOwner):
            def __init__(self): pass
            def snapshot(self, sid, consumer=None):
                seen.append((sid, round(B._recall_deadline.at - time.monotonic())))
                if sid == 'ses_slow':
                    raise TimeoutError('remote_owner_read_deadline')
                return {'privacy_inputs': []}
            def is_heavy(self, sid): return sid == 'ses_big'
        bridge.owner, bridge.epoch, bridge.hs = O(), None, type('H', (), {'request': lambda *a, **k: None})()
        bridge.warm_caches()
        self.assertEqual([s for s, _ in seen], ['ses_slow', 'ses_small'])  # no cold export of the large session
        self.assertTrue(all(b == B.WARM_CACHE_READ_S for _, b in seen))  # every read had the bounded budget
        self.assertIsNone(getattr(B._recall_deadline, 'at', None))


class OverBudgetSnapshotsFailFastForAutomaticRecall(unittest.TestCase):
    """A session whose verified snapshot never fits the reuse budget is re-verified in full on every read; an automatic
    recall answers at once instead of spending its 1.4 s on it (manual and deep recalls still read it)."""
    def test_the_reuse_layer_records_an_over_budget_snapshot_and_the_owner_reports_it(self):
        from engmem.sources.owner import SUMMARY
        class R(Reader):
            def probe(self, ids, *, require_scope=False): return 'same'
            snapshot_probe = probe
            def snapshot(self, sid, consumer=None):
                return {'session': {'id': sid}, 'ancestors': [], 'ancestry_privacy_complete': True, 'blob': 'x' * 32}
        reader = R(0, {})
        reader.expected = None
        B.reuse_verified_snapshots(reader)
        owner = B.SessionAffineOwner(reader, lambda: R(0, {}))
        with unittest.mock.patch.object(B, 'SNAPSHOT_REUSE_BYTES', 10):
            reader.snapshot('ses_huge', SUMMARY)
        self.assertTrue(owner.oversize('ses_huge'))
        self.assertFalse(owner.oversize('ses_other'))
        reader.__dict__['oversize_sessions']['ses_huge'] = (time.monotonic() - 601, 1)
        self.assertFalse(owner.oversize('ses_huge'))  # expires: the session is tried again

    def test_a_snapshot_within_budget_is_retained_and_never_flagged(self):
        from engmem.sources.owner import SUMMARY
        class R(Reader):
            def probe(self, ids, *, require_scope=False): return 'same'
            snapshot_probe = probe
            def snapshot(self, sid, consumer=None):
                return {'session': {'id': sid}, 'ancestors': [], 'ancestry_privacy_complete': True}
        reader = R(0, {}); reader.expected = None
        B.reuse_verified_snapshots(reader)
        owner = B.SessionAffineOwner(reader, lambda: R(0, {}))
        reader.snapshot('ses_ok', SUMMARY)
        self.assertFalse(owner.oversize('ses_ok'))

    def test_an_automatic_recall_answers_at_once_and_a_manual_one_still_reads(self):
        from engmem.tests.test_recall_fence import BridgeRecallFence
        fx = BridgeRecallFence(); fx.setUp()
        owner = B.SessionAffineOwner(Reader(0, {}), lambda: Reader(0, {}))
        owner.__dict__['oversize'] = lambda sid: sid == 'ses_component'
        owner.__dict__['session_directory'] = lambda sid: '/tmp'
        fx.bridge.owner = owner
        frame = fx.call()
        self.assertEqual((frame['status'], frame['reason']), ('unavailable', 'owner_snapshot_over_budget'))
        fx.bridge._scope.assert_not_called()
        fx.body['mode'] = 'manual'
        fx.bridge.cfg['retrieval']['manual_recall'] = True
        try:
            frame = fx.call()
        except Exception:
            frame = {}
        self.assertNotEqual(frame.get('reason'), 'owner_snapshot_over_budget')  # a manual recall reads it

    def test_reader_state_beside_a_small_snapshot_never_flags_the_session(self):
        from engmem.sources.owner import SUMMARY
        class R(Reader):
            def probe(self, ids, *, require_scope=False): return 'same'
            snapshot_probe = probe
            def snapshot(self, sid, consumer=None):
                return {'session': {'id': sid}, 'ancestors': [], 'ancestry_privacy_complete': True}
        reader = R(0, {}); reader.expected = None
        reader._remote_outputs = {'big': 'y' * 4096}  # reader state retained beside the snapshot
        B.reuse_verified_snapshots(reader)
        owner = B.SessionAffineOwner(reader, lambda: R(0, {}))
        with unittest.mock.patch.object(B, 'SNAPSHOT_REUSE_BYTES', 1500):
            reader.snapshot('ses_main', SUMMARY)
        self.assertFalse(owner.oversize('ses_main'))
