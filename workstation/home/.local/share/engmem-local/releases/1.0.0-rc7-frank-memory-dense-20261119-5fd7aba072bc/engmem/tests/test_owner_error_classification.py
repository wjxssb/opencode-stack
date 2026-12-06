"""Owner export failures that state nothing about a session keep its admission; gap rows mean open work (2026-10-24).

Measured defects: 321 HTTP 409 (owner_material_generation_changed) and 4081 HTTP 503 refusals in two days; a 409 on
the `since` request escaped the reader raw, the coordinator mapped every unknown code to owner_scope_unavailable and
withdrew CURRENT sessions (16 times; 209 recalls of one active session denied for two hours); the scope-gap backoff
re-withdrew GAP sessions 1202 times; 378 gap rows stayed open for sessions capture could not act on.
"""
import copy
import json
import os
import unittest
from unittest.mock import patch

from engmem.coordinator import OwnerUnreachable, export_fact, transient_class, unreachable_code
from engmem.sources.owner import SUMMARY, OwnerExportError
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_capture_scheduling as scheduling
from engmem.tests import test_incremental_export as incremental
from engmem.tests import test_remote_owner


def raising(exc):
    def scope_for(account, directory, sid):
        raise exc
    return scope_for


class ExportErrorClassification(unittest.TestCase):
    """A coordinator with the scheduling fixture's remote reader (five CURRENT sessions with one episode each)."""

    def setUp(self):
        self.base = scheduling.CaptureScheduling()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.cap, self.store, self.reader = self.base.cap, self.base.store, self.base.reader
        self.coordinator, self.root, self.scope = self.cap.coordinator, self.base.root, self.base.scope
        self.reader.remote = True
        self.reader.scope_for = lambda account, directory, sid: self.scope

    def state(self, sid):
        admission = self.store.admission(sid)
        return (admission['state'], admission['reason'], admission['updated_at'],
                self.store.q("SELECT count(*) FROM episodes WHERE session_id=? AND status='current'", (sid,))[0][0],
                self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0])

    def test_classification_of_export_failures(self):
        self.assertIsNone(export_fact(OwnerExportError('remote_owner_http_409')))
        self.assertIsNone(export_fact(OwnerExportError('remote_owner_http_500')))
        self.assertIsNone(export_fact(OwnerExportError('remote_owner_http_503')))
        self.assertIsNone(export_fact(OwnerExportError('remote_owner_unavailable')))
        self.assertIsNone(export_fact(OwnerExportError('remote_owner_export_moved')))
        self.assertIsNone(export_fact(OSError('link down')))
        self.assertIsNone(export_fact(ValueError('owner_journal_fold_memo_inconsistent')))
        for fact in ('remote_owner_scope_unavailable', 'remote_owner_scope_invalid', 'remote_owner_assembled_byte_budget',
                     'remote_owner_delta_invalid', 'owner_journal_integrity', 'remote_owner_scope_projection:owner_projection_budget'):
            self.assertEqual(export_fact(OwnerExportError(fact)), fact)
        self.assertEqual(unreachable_code(OwnerExportError('remote_owner_http_409')), 'remote_owner_http_409')
        self.assertEqual(unreachable_code(KeyError('a quoted owner value')), 'unexpected:KeyError')
        self.assertEqual(transient_class('remote_owner_http_409'), 'revision_pending')
        self.assertEqual(transient_class('remote_owner_http_404'), 'owner_refused')
        self.assertEqual(transient_class('remote_owner_http_500'), 'temporarily_unavailable')
        self.assertEqual(transient_class('remote_owner_http_503'), 'temporarily_unavailable')
        self.assertEqual(transient_class('unexpected:OSError'), 'unexpected_error')
        self.assertEqual(transient_class('remote_owner_read_deadline'), 'read_timeout')

    def test_owner_refusals_and_transport_failures_at_the_scope_read_keep_the_admission(self):
        sid = 'ses_old_1'
        before = self.state(sid)
        self.assertEqual(before[0], 'CURRENT'); self.assertGreater(before[3], 0)
        for exc, klass in ((OwnerExportError('remote_owner_http_409'), 'revision_pending'),
                           (OwnerExportError('remote_owner_http_500'), 'temporarily_unavailable'),
                           (OwnerExportError('remote_owner_http_404'), 'owner_refused'),
                           (OwnerExportError('remote_owner_unavailable'), 'temporarily_unavailable'),
                           (OSError('link down'), 'unexpected_error')):
            self.reader.scope_for = raising(exc)
            with self.assertRaises(OwnerUnreachable) as raised:
                self.coordinator.sync(sid, str(self.root))
            self.assertEqual(transient_class(str(raised.exception)), klass)
            self.assertEqual(self.state(sid), before)
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE state='open'")[0][0], 0)

    def test_a_negative_scope_attestation_still_withdraws_and_names_its_code(self):
        sid = 'ses_old_2'
        self.reader.scope_for = raising(OwnerExportError('remote_owner_scope_unavailable'))
        with self.assertLogs('engmem.capture', level='INFO') as logged:
            result = self.coordinator.sync(sid, str(self.root))
        self.assertEqual(result['state'], 'GAP')
        state = self.state(sid)
        self.assertEqual((state[0], state[1], state[3]), ('GAP', 'owner_scope_unavailable', 0))
        self.assertGreater(state[4], 0)
        self.assertTrue(any('"code": "remote_owner_scope_unavailable"' in line and '"prior": "CURRENT"' in line for line in logged.output))
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE state='open' AND stream_id=?", ('owner:' + sid,))[0][0], 1)

    def test_a_repeated_withdrawal_for_the_same_reason_changes_nothing(self):
        sid = 'ses_old_3'
        self.reader.scope_for = raising(OwnerExportError('remote_owner_scope_unavailable'))
        self.assertEqual(self.coordinator.sync(sid, str(self.root))['state'], 'GAP')
        after_first = self.state(sid)
        with self.assertNoLogs('engmem.capture', level='INFO'):
            self.assertEqual(self.coordinator._scope_unavailable(sid), {'allowed': False, 'state': 'GAP', 'reason': 'owner_scope_unavailable'})
            self.assertEqual(self.coordinator.sync(sid, str(self.root))['state'], 'GAP')
        self.assertEqual(self.state(sid), after_first)
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE stream_id=?", ('owner:' + sid,))[0][0], 1)
        # Another reason is a new fact: it is recorded.
        with self.assertLogs('engmem.capture', level='INFO'):
            self.coordinator._scope_unavailable(sid, reason='owner_export_incomplete_byte_budget', code='remote_owner_assembled_byte_budget')
        self.assertEqual(self.store.admission(sid)['reason'], 'owner_export_incomplete_byte_budget')
        # A session never admitted here: its gap is recorded once; the backoff's re-probes say nothing new.
        with self.assertLogs('engmem.capture', level='INFO'):
            self.coordinator._scope_unavailable('ses_never_admitted')
        with self.assertNoLogs('engmem.capture', level='INFO'):
            self.assertEqual(self.coordinator._scope_unavailable('ses_never_admitted')['state'], 'GAP')
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE stream_id='owner:ses_never_admitted'")[0][0], 1)
        self.assertIsNone(self.store.admission('ses_never_admitted'))

    def test_resolved_gap_recurrence_preserves_history_and_open_occurrence_deduplication(self):
        report={'code':'owner_export_incomplete_byte_budget','state':'GAP','epoch_id':self.base.receipt['epoch_id']}
        with self.store.tx() as db:
            first=self.store.add_gap(db,'owner:ses_old_0',report,now=0)
            self.store.resolve_gap(db,first,{'reason':'verified_recovery','revision':123})
        original=tuple(self.store.q("SELECT * FROM gaps WHERE gap_id=?",(first,))[0])
        with self.store.tx() as db:
            second=self.store.add_gap(db,'owner:ses_old_0',report,now=20)
            self.assertEqual(second,self.store.add_gap(db,'owner:ses_old_0',report,now=30))
        self.assertNotEqual(first,second)
        self.assertEqual(tuple(self.store.q("SELECT * FROM gaps WHERE gap_id=?",(first,))[0]),original)
        self.assertEqual(tuple(self.store.q("SELECT state,created_at,updated_at FROM gaps WHERE gap_id=?",(second,))[0]),('open',20,20))
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE stream_id='owner:ses_old_0'")[0][0],2)

    def test_recurrent_gap_during_fenced_admission_does_not_repeat_withdrawal(self):
        sid='ses_old_3';self.coordinator._scope_unavailable(sid)
        first=self.store.q("SELECT gap_id FROM gaps WHERE stream_id=? AND state='open'",('owner:'+sid,))[0][0]
        with self.store.tx() as db:self.store.resolve_gap(db,first,{'reason':'earlier_reconciliation'})
        before=self.state(sid)
        self.assertEqual(self.coordinator._scope_unavailable(sid)['state'],'GAP')
        self.assertEqual(self.coordinator._scope_unavailable(sid)['state'],'GAP')
        self.assertEqual(self.state(sid),before)
        rows=self.store.q("SELECT gap_id,state FROM gaps WHERE stream_id=?",('owner:'+sid,))
        self.assertEqual(len(rows),2);self.assertEqual(sum(row[1]=='open' for row in rows),1)
        self.assertEqual(self.store.q("SELECT state FROM gaps WHERE gap_id=?",(first,))[0][0],'resolved')

    def test_fold_failures_are_classified_the_same_way(self):
        sid = 'ses_old_4'
        before = self.state(sid)
        self.base.add_mutation(sid, 'user', {'text': 'a change the probe sees'})
        for exc in (OwnerExportError('remote_owner_http_409'), OwnerExportError('remote_owner_http_503'),
                    ValueError('owner_journal_fold_memo_inconsistent')):
            with patch.object(self.coordinator, '_fold', side_effect=exc):
                with self.assertRaises(OwnerUnreachable):
                    self.coordinator.sync(sid, str(self.root))
            self.assertEqual(self.state(sid), before)
        with patch.object(self.coordinator, '_fold', side_effect=OwnerExportError('remote_owner_assembled_byte_budget')):
            self.assertEqual(self.coordinator.sync(sid, str(self.root))['reason'], 'owner_export_incomplete_byte_budget')
        self.assertEqual(self.store.admission(sid)['state'], 'GAP')
        sid = 'ses_old_0'
        self.base.add_mutation(sid, 'user', {'text': 'another change'})
        with patch.object(self.coordinator, '_fold', side_effect=OwnerExportError('remote_owner_delta_invalid')):
            with self.assertLogs('engmem.capture', level='INFO') as logged:
                self.assertEqual(self.coordinator.sync(sid, str(self.root))['reason'], 'owner_scope_unavailable')
        self.assertTrue(any('"code": "remote_owner_delta_invalid"' in line for line in logged.output))

    def seed_gap(self, db, sid):
        self.store.add_gap(db, 'owner:' + sid, {'code': 'owner_scope_unavailable', 'state': 'GAP', 'epoch_id': self.base.receipt['epoch_id']})

    def test_reconcile_resolves_only_the_gaps_capture_cannot_act_on(self):
        epoch_id = self.base.receipt['epoch_id']
        gone, here = '/nonexistent/opencode-memory-test/' + os.urandom(4).hex(), str(self.root)
        with self.store.tx() as db:
            for sid in ('ses_old_0', 'ses_ghost', 'ses_legacy', 'ses_gone', 'ses_here', 'ses_new', 'ses_gone_unlisted'):
                self.seed_gap(db, sid)
            for sid, directory in (('ses_gone', gone), ('ses_here', here)):
                self.store.set_admission(db, sid, self.scope.as_dict(), 'rev', 2, 'GAP', 'owner_scope_unavailable', trust_epoch_id=epoch_id)
                self.store.upsert_session(db, sid, scope_key_='k', directory=directory, info={'id': sid, 'time': {'updated': 1}})
        listed = {'ses_old_0': here, 'ses_legacy': here, 'ses_gone': gone, 'ses_here': here, 'ses_new': here, 'ses_gone_unlisted': gone}
        counts = self.cap.reconcile_gaps(listed, created={'ses_legacy': 500, 'ses_new': 5000}, t0=1000)
        self.assertEqual(counts, {'admission_current': 1, 'session_untracked': 1, 'legacy_before_epoch': 1, 'scope_directory_absent': 2})
        still_open = {row[0] for row in self.store.q("SELECT stream_id FROM gaps WHERE state='open'")}
        self.assertEqual(still_open, {'owner:ses_here', 'owner:ses_new'})
        self.assertEqual(self.store.admission('ses_gone')['state'], 'GAP')  # admission is not what reconcile changes
        self.assertEqual(self.store.admission('ses_old_0')['state'], 'CURRENT')
        resolved = {row[0]: json.loads(row[1]) for row in self.store.q("SELECT stream_id, resolution_json FROM gaps WHERE state='resolved'")}
        self.assertEqual(resolved['owner:ses_gone_unlisted']['reason'], 'scope_directory_absent')
        self.assertEqual(resolved['owner:ses_old_0']['reason'], 'admission_current')
        # A failed listing calls nothing untracked; the rest stands.
        with self.store.tx() as db:
            self.seed_gap(db, 'ses_ghost_2')
        self.assertEqual(self.cap.reconcile_gaps(None), {})

    def test_the_owner_cycle_reconciles_gaps_on_its_schedule(self):
        with self.store.tx() as db:
            self.seed_gap(db, 'ses_old_0'); self.seed_gap(db, 'ses_ghost')
        self.cap._last_reconcile = 0.0
        result = self.cap.cycle()
        self.assertEqual(result['gaps_resolved'], {'admission_current': 1, 'session_untracked': 1})
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE state='open'")[0][0], 0)
        self.assertNotIn('gaps_resolved', self.cap.cycle())  # not due again yet


class DeltaMovedFallsBack(unittest.TestCase):
    """A 409 on the `since` request (the session moved) is answered by the plain read, never raised raw."""

    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True
        self.page_entries = 10_000
        self.delta_handler = lambda db, request: incremental.delta_answer(self, db, request)

    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode

    def moved_on_since(self, reader):
        original = reader._request
        def request(path, body=None, **kw):
            if ((body or {}).get('v2') or {}).get('since'):
                raise OwnerExportError('remote_owner_http_409')
            return original(path, body, **kw)
        return patch.object(reader, '_request', side_effect=request)

    def test_the_reader_falls_back_to_the_plain_read(self):
        self.source.session()
        self.source.append(row=self.source.row('public original', mid='msg_original'))
        self.remote.snapshot('ses_epoch', SUMMARY)
        self.source.append(row={**self.source.row('a new user message', mid='msg_new'), 'seq': 2})
        mark = len(self.requests)
        with self.moved_on_since(self.remote):
            value = self.remote.snapshot('ses_epoch', SUMMARY)
        fresh = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner),
                                  epoch=self.source.epoch).snapshot('ses_epoch', SUMMARY)
        self.assertEqual({k: value.get(k) for k in incremental.FIELDS}, {k: fresh.get(k) for k in incremental.FIELDS})
        self.assertEqual(self.remote.transport_stats.get('delta_moved'), 1)
        self.assertEqual(self.remote.transport_stats['delta_fallback'], 0)
        self.assertIn('main', [('since' if 'since' in (r.get('v2') or {}) else 'main') for r in self.requests[mark:]])

    def test_capture_keeps_the_session_current_through_it(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        self.source.append(row={**self.source.row('public later revision', mid='msg_later'), 'seq': 3})
        with self.moved_on_since(self.remote):
            result = coordinator.sync('ses_epoch', str(self.source.root))
        self.assertEqual(result['state'], 'CURRENT')
        self.assertEqual(coordinator.store.admission('ses_epoch')['state'], 'CURRENT')
        self.assertEqual(coordinator.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], 0)
        # every owner read of this sync (scope, fold, final check) met the 409 and fell back
        self.assertGreaterEqual(self.remote.transport_stats.get('delta_moved', 0), 1)


if __name__ == '__main__':
    unittest.main()
