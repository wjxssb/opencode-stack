"""Export protocol v2 `since` (incremental session export) through real authenticated HTTP and the production reader,
ACP originals carried as verified references, and capture's handling of unfinished owner reads."""
import copy
import hashlib
import json
import time
import unittest
from unittest.mock import patch

from engmem.sources import remote_owner
from engmem.sources.owner import SUMMARY, PrivacyRef, OwnerExportError
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_remote_owner


def delta_answer(case, db, request):
    """The owner's ownerDelta (owner-material.ts), over the fixture database: per session unchanged / delta (the journal
    entries after the revision and the rows they changed) / full_required / deleted."""
    epoch = case.source.epoch['epoch_id']
    v2 = request['v2']; since = v2['since']; known = v2.get('known') or {}
    rank = {'unchanged': 0, 'delta': 1, 'deleted': 2, 'full_required': 3}
    sessions, generation, overall = [], {}, 'unchanged'
    for sid, s in since.items():
        pre = f'owner-evidence/v2/{epoch}/{sid}/'
        row = db.execute('SELECT * FROM session_v2 WHERE id=?', (sid,)).fetchone(); row = dict(row) if row else None
        seq = db.execute('SELECT seq FROM event_sequence WHERE aggregate_id=?', (sid,)).fetchone()
        generation[sid] = gen = seq[0] if seq else None
        head = db.execute('SELECT value FROM kv WHERE key=?', (pre + 'head',)).fetchone()
        head = json.loads(head[0]) if head else None
        stats = db.execute('SELECT count(*), coalesce(sum(length(cast(data as blob))),0), max(seq) FROM session_message WHERE session_id=?', (sid,)).fetchone()
        delta = {'state': 'unchanged', 'base_revision': s['revision'], 'new_revision': (head or {}).get('revision', 0),
                 'new_sha256': (head or {}).get('sha256'), 'generation': gen, 'rows_changed': [], 'rows_deleted': [],
                 'rows': {'count': stats[0] + getattr(case, 'delta_lie', 0), 'bytes': stats[1], 'max_seq': stats[2]}}
        def answer(state, reason):
            sessions.append({'session_id': sid, 'session_row': row, 'message_rows': [], 'event_seq': gen, 'kv': [],
                             'scope_checks': [], 'journal_after_revision': s['revision'], 'journal_complete': True,
                             'delta': {**delta, 'state': state, 'reason': reason}})
        if getattr(case, 'delta_force', None):
            answer(case.delta_force, 'fixture'); continue
        if row is None and gen is None:
            answer('deleted', 'session_absent'); continue
        base = db.execute('SELECT value FROM kv WHERE key=?', (pre + f"entry/{s['revision']:016}",)).fetchone()
        if head is None or base is None or json.loads(base[0])['sha256'] != s['sha256']:
            answer('full_required', 'base_mismatch'); continue
        entries = []
        if head['revision'] == s['revision']:
            if gen != s['generation']:
                answer('full_required', 'generation_outside_journal'); continue
        else:
            entries = [dict(item) for item in db.execute('SELECT key,value FROM kv WHERE key>? AND key<? ORDER BY key',
                                                          (pre + f"entry/{s['revision']:016}", pre + 'entry0'))]
            delta['state'] = 'delta'
        mutated = list(dict.fromkeys(m['message_id'] for item in entries for m in json.loads(item['value']).get('message_mutations') or []))
        rows = [dict(item) for item in db.execute(
            f"SELECT * FROM session_message WHERE session_id=? AND id IN ({','.join('?' * len(mutated))}) ORDER BY seq", (sid, *mutated))] if mutated else []
        delta['rows_changed'] = [item['id'] for item in rows]
        delta['rows_deleted'] = [mid for mid in mutated if mid not in delta['rows_changed']]
        kv = [dict(item) for item in db.execute('SELECT key,value FROM kv WHERE key=? OR key=? ORDER BY key', ('session-frames/' + sid, pre + 'head'))]
        scope_prefix = f"owner-scope/v1/{epoch}/{hashlib.sha256(str(case.source.root).encode()).hexdigest()}/"
        kv.extend(dict(item) for item in db.execute('SELECT key,value FROM kv WHERE key>=? AND key<? ORDER BY key', (scope_prefix, scope_prefix + '￿')))
        for item in kv:
            sha = hashlib.sha256(item['value'].encode()).hexdigest()
            if sha in known.get('kv', []) and not item['key'].endswith('/head'):
                item['value_stub'] = {'bytes': len(item['value'].encode()), 'sha256': sha}; item['value'] = ''
        kv.extend(entries)
        checks = [{'head_key': item['key'], 'value_sha256': hashlib.sha256(item['value'].encode()).hexdigest(), 'current': case.scope_current}
                  for item in kv if item['key'].startswith('owner-evidence/') and item['key'].endswith('/head')]
        sessions.append({'session_id': sid, 'session_row': row, 'message_rows': rows, 'event_seq': gen, 'kv': kv,
                         'scope_checks': checks, 'journal_after_revision': s['revision'], 'journal_complete': True, 'delta': delta})
    for item in sessions:
        if rank[item['delta']['state']] > rank[overall]:
            overall = item['delta']['state']
    supplemental = copy.deepcopy(case.supplemental)
    outputs = supplemental.get('full_outputs', [])
    supplemental['full_output_stubs'] = [{k: v for k, v in o.items() if k != 'content_base64'} for o in outputs if o['sha256'] in known.get('outputs', [])]
    supplemental['full_outputs'] = [o for o in outputs if o['sha256'] not in known.get('outputs', [])]
    return {'schema': 'opencode-owner-material/v1', 'owner': case.owner, 'session_id': request['session_id'],
            'consistent': True, 'privacy_admission_required': True,
            'budgets': {'max_rows': 20000, 'max_journal': 20000, 'max_ancestors': 32, 'max_bytes': 32 * 1024 * 1024},
            'observed_at_ms': 1, 'sessions': sessions, 'supplemental': supplemental,
            'export': {'mode': 'delta', 'generation': generation, 'delta': overall}}


FIELDS = ('watermark', 'message_rows', 'gaps', 'privacy_complete', 'session', 'scope_observation', 'trust_state', 'deleted')


class IncrementalExport(unittest.TestCase):
    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True
        self.page_entries = 10_000  # a paging owner: cursors are honoured, pages say where they start and end
        self.delta_handler = lambda db, request: delta_answer(self, db, request)
        self.source.session()
        self.source.append(row=self.source.row('public original 中文', mid='msg_original'))

    def fresh(self):
        """What a reader that never read this session sees now (a plain read)."""
        reader = RemoteOwnerReader(self.remote.base, 'fixture', expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)
        return reader.snapshot('ses_epoch', SUMMARY)

    def read(self):
        return self.remote.snapshot('ses_epoch', SUMMARY)

    def kinds(self, since):
        out = []
        for request in self.requests[since:]:
            v2 = request.get('v2') or {}
            out.append('since' if 'since' in v2 else 'rows' if 'rows_after' in v2 else 'slice' if 'slice' in v2 else 'main')
        return out

    def assertSame(self, value, expected):
        self.assertEqual({k: value.get(k) for k in FIELDS}, {k: expected.get(k) for k in FIELDS})

    def test_unchanged_session_is_answered_by_one_since_request(self):
        first = self.read()
        mark = len(self.requests)
        again = self.read()
        self.assertEqual(self.kinds(mark), ['since'])
        self.assertSame(again, first)
        self.assertEqual(self.remote.transport_stats['delta_unchanged'], 1)

    def test_appends_updates_and_deletes_by_delta_equal_a_plain_read_at_every_revision(self):
        self.read()
        steps = [
            lambda: self.source.append(row={**self.source.row('a new user message', mid='msg_new'), 'seq': 2}),
            lambda: self.source.append(row={**self.source.row('the tool result, revised', mid='msg_original')}),
            lambda: self.source.append(row={**self.source.row('assistant', mid='msg_assistant', kind='assistant'), 'seq': 3}),
            lambda: self.source.append(row={**self.source.row('a new user message', mid='msg_new'), 'seq': 2}, op='delete'),
            lambda: None,
        ]
        for step in steps:
            step()
            mark = len(self.requests)
            value = self.read()
            self.assertEqual(self.kinds(mark), ['since'], 'one request per read, no rows listing')
            self.assertSame(value, self.fresh())
            self.assertEqual(value['gaps'], [])
        self.assertEqual(self.remote.transport_stats['delta'], 4)
        self.assertEqual(self.remote.transport_stats['delta_fallback'], 0)

    def test_full_required_deleted_and_old_owners_fall_back_to_the_plain_read(self):
        self.read()
        for state in ('full_required', 'deleted'):
            self.delta_force = state
            self.source.append(row={**self.source.row('more ' + state, mid='msg_' + state)})
            mark = len(self.requests)
            self.assertSame(self.read(), self.fresh())
            self.assertEqual(self.kinds(mark)[0], 'since')
            self.assertIn('main', self.kinds(mark))
        self.delta_force = None
        # an owner that does not know `since` answers the plain request: read the usual way from then on
        self.delta_handler = None
        self.source.append(row={**self.source.row('old owner', mid='msg_old')})
        self.assertSame(self.read(), self.fresh())
        self.assertIs(self.remote._delta_supported, False)
        mark = len(self.requests)
        self.read()
        self.assertNotIn('since', self.kinds(mark))

    def test_a_held_body_evicted_or_rows_that_disagree_with_the_owner_never_admit_a_delta(self):
        self.read()
        self.remote._bodies.clear(); self.remote._body_bytes = 0
        self.source.append(row={**self.source.row('after eviction', mid='msg_evicted'), 'seq': 2})
        self.assertSame(self.read(), self.fresh())
        self.assertEqual(self.remote.transport_stats['delta_fallback'], 1)
        self.delta_lie = 1
        self.source.append(row={**self.source.row('owner disagrees', mid='msg_lie'), 'seq': 3})
        self.assertSame(self.read(), self.fresh())
        self.assertEqual(self.remote.transport_stats['delta_fallback'], 2)

    def test_held_revisions_are_reanchored_and_cleared_on_owner_restart(self):
        self.read()
        self.remote._exports['ses_epoch']['anchored'] -= remote_owner.DELTA_REANCHOR_S + 1
        mark = len(self.requests)
        self.read()
        self.assertNotIn('since', self.kinds(mark))
        self.assertEqual(self.remote._exports['ses_epoch']['deltas'], 0)
        self.remote._exports['ses_epoch']['deltas'] = remote_owner.DELTA_REANCHOR_COUNT
        mark = len(self.requests)
        self.read()
        self.assertNotIn('since', self.kinds(mark))
        self.remote._clear_bodies()
        self.assertEqual(len(self.remote._exports), 0)

    def test_terminal_delete_is_verified_by_the_plain_read(self):
        self.read()
        db = self.source.db
        self.source.append(row=self.source.row('public original 中文', mid='msg_original'), op='delete', event='session.deleted')
        db.execute("DELETE FROM session_v2 WHERE id='ses_epoch'"); db.execute("DELETE FROM event_sequence WHERE aggregate_id='ses_epoch'"); db.commit()
        mark = len(self.requests)
        value = self.read()
        self.assertEqual(self.kinds(mark)[0], 'since')
        self.assertIn('main', self.kinds(mark))
        self.assertSame(value, self.fresh())

    def test_export_state_is_kept_only_after_a_successful_snapshot(self):
        with patch('engmem.sources.owner._snapshot_epoch', side_effect=OwnerExportError('fixture')):
            with self.assertRaises(OwnerExportError):
                self.read()
        self.assertEqual(len(self.remote._exports), 0)
        self.read()
        self.assertIn('ses_epoch', self.remote._exports)


class PrivacyReferences(unittest.TestCase):
    """ACP originals reach consumers by reference: every verdict equals the one over the parsed originals."""

    def originals(self, *texts):
        raws = [json.dumps([{'role': 'user', 'content': text}]) for text in texts]
        return raws, PrivacyRef(raws, hashlib.sha256('|'.join(raws).encode()).hexdigest())

    def test_capture_and_turn_start_verdicts_equal_the_parsed_originals(self):
        from engmem.coordinator import _privacy_elements, privacy_of
        from engmem.privacy import Redactor
        from engmem.turn_start import Privacy
        redactor = Redactor(b'r' * 32)
        for texts in (['public text', 'more public text'], ['token sk-ant-api03-' + 'A' * 90, 'x'],
                      ['<private>do not keep</private>', 'public']):
            raws, ref = self.originals(*texts)
            parsed = [json.loads(raw) for raw in raws]
            expected_secrets, expected_private = set(), False
            for element, depth in _privacy_elements(['session', *parsed]):
                if element == 'session':
                    continue
                found, flag = privacy_of(redactor, element, depth); expected_secrets |= found; expected_private |= flag
            got_secrets, got_private = set(), False
            for element, depth in _privacy_elements(['session', ref]):
                if element == 'session':
                    continue
                self.assertIsInstance(element, PrivacyRef)
                coordinator = type('C', (), {'redactor': redactor, '_privacy_memo': {}})()
                from engmem.coordinator import Coordinator
                found, flag = Coordinator._privacy_of(coordinator, element, depth)
                got_secrets |= found; got_private |= flag
                self.assertEqual(Privacy(redactor)(element, depth), expected_private)
            self.assertEqual((got_secrets, got_private), (expected_secrets, expected_private))

    def test_reference_is_immutable_shared_by_copies_and_keyed_by_its_digest(self):
        raws, ref = self.originals('a', 'b')
        self.assertIs(copy.deepcopy(ref), ref)
        self.assertEqual(len(ref), 2)
        self.assertEqual(ref.values(), [json.loads(raw) for raw in raws])
        with self.assertRaises(OwnerExportError):
            PrivacyRef(raws, 'not-a-digest')

    def test_snapshot_carries_verified_acp_history_by_reference(self):
        case = test_owner_fixture()
        case.session()
        binding = {'scope': 'main', 'hostSessionID': 'ses_epoch', 'workspace': str(case.root)}
        payload = {'surface': 'acp', 'operation_id': 'acp_1', 'operation': 'read', 'binding': binding}
        case.append(row=case.row('the message', mid='msg_src'))
        case.append(event='owner.coverage_intent', payload=payload)
        raw = json.dumps([{'role': 'user', 'content': 'original <private>x</private>'}])
        entry = case.append(event='owner.coverage_completed', payload={**payload, 'outcome': 'completed',
            'originals': [{'raw_json': raw, 'source': {'messageID': 'msg_src'}}]})
        case.reader.acp_reader = type('V', (), {'verify_history': lambda self, captures, fingerprint=None: {'status': 'verified'}})()
        value = case.reader.snapshot('ses_epoch')
        refs = [item for item in value['privacy_inputs'] if isinstance(item, PrivacyRef)]
        self.assertEqual([ref.digest for ref in refs], [entry['sha256']])
        self.assertEqual(refs[0].values(), [json.loads(raw)])
        self.assertFalse(any(isinstance(item, list) and item == json.loads(raw) for item in value['privacy_inputs']))


class PackedOriginals(unittest.TestCase):
    def test_a_remote_fold_keeps_originals_compressed_and_hands_out_the_same_values(self):
        case = test_owner_fixture()
        case.reader.remote = True  # the remote reader's fold (no local ACP helper reads the originals)
        case.session()
        binding = {'scope': 'main', 'hostSessionID': 'ses_epoch', 'workspace': str(case.root)}
        payload = {'surface': 'acp', 'operation_id': 'acp_1', 'operation': 'read', 'binding': binding}
        case.append(row=case.row('the message', mid='msg_src'))
        case.append(event='owner.coverage_intent', payload=payload)
        raws = [json.dumps([{'role': 'user', 'content': f'original {n} ' + 'x' * 2000}]) for n in range(3)]
        entry = case.append(event='owner.coverage_completed', payload={**payload, 'outcome': 'completed',
            'originals': [{'raw_json': raw, 'source': {'messageID': 'msg_src'}} for raw in raws]})
        case.reader.acp_reader = type('V', (), {'verify_history': lambda self, captures, fingerprint=None: {'status': 'verified'}})()
        value = case.reader.snapshot('ses_epoch', SUMMARY)
        refs = [item for item in value['privacy_inputs'] if isinstance(item, PrivacyRef)]
        self.assertEqual([ref.digest for ref in refs], [entry['sha256']])
        self.assertEqual(refs[0].values(), [json.loads(raw) for raw in raws])
        self.assertEqual(len(refs[0]), 3)
        fold = case.reader._cached_fold('ses_epoch')
        self.assertTrue(all('raw_json' not in o for c in fold.acp_history for o in c.get('originals') or []))
        self.assertLess(len(fold.acp_packed[0][0]), sum(map(len, raws)) / 4)
        self.assertEqual(value['gaps'], [])

    def test_an_original_without_its_bytes_is_still_a_history_gap(self):
        case = test_owner_fixture()
        case.reader.remote = True
        case.session()
        binding = {'scope': 'main', 'hostSessionID': 'ses_epoch', 'workspace': str(case.root)}
        payload = {'surface': 'acp', 'operation_id': 'acp_1', 'operation': 'read', 'binding': binding}
        case.append(row=case.row('the message', mid='msg_src'))
        case.append(event='owner.coverage_intent', payload=payload)
        case.append(event='owner.coverage_completed', payload={**payload, 'outcome': 'completed',
            'originals': [{'source': {'messageID': 'msg_src'}}]})
        case.reader.acp_reader = type('V', (), {'verify_history': lambda self, captures, fingerprint=None: {'status': 'verified'}})()
        self.assertIn('acp_cas_history_not_bound', {g['code'] for g in case.reader.snapshot('ses_epoch', SUMMARY)['gaps']})


def test_owner_fixture():
    from engmem.tests import test_owner_export
    case = test_owner_export.OwnerEpochSnapshotTests()
    case.setUp()
    return case


class CaptureUnfinishedReads(unittest.TestCase):
    """An owner read that did not finish (timeout, mid-change) keeps the prior verified admission; nothing is withdrawn."""

    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)

    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode
    assert_withdrawn = test_remote_owner.RemoteOwnerEpochTests.assert_withdrawn

    def capture(self, coordinator):
        from engmem.capture import Capture
        capture = Capture.__new__(Capture); capture.cfg = coordinator.cfg; capture.store = coordinator.store
        capture.coordinator = coordinator; capture.directories = [str(self.source.root)]
        capture._legacy_settled = set(); capture.skill_ledger = None; capture.progress = None
        capture.stats = {'errors': 0, 'records_inserted': 0, 'sessions_synced': 0, 'cycles': 0}
        capture.sessions = lambda: [{'id': 'ses_epoch', 'location': {'directory': str(self.source.root)}, 'time': {'created': 1, 'updated': 4}}]
        return capture

    def assert_kept(self, coordinator):
        self.assertEqual(coordinator.store.admission('ses_epoch')['state'], 'CURRENT')
        self.assertEqual(coordinator.store.q('SELECT status FROM episodes')[0][0], 'current')
        self.assertEqual(coordinator.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], 0)

    def test_a_read_timeout_with_the_owner_answering_identity_keeps_admission(self):
        from engmem.coordinator import OwnerUnreachable
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        capture = self.capture(coordinator)
        for reason in ('remote_owner_read_deadline', 'remote_owner_export_moved', 'remote_owner_http_503'):
            with patch.object(coordinator, 'sync', side_effect=OwnerUnreachable(reason)):
                result = capture._owner_cycle()
            self.assertEqual(result['errors'][0]['reason'], reason)
            self.assert_kept(coordinator)
        self.assertEqual(capture.stats['owner_transient'], 3)

    def test_other_capture_failures_still_withdraw(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        with patch.object(coordinator, 'sync', side_effect=RuntimeError('fixture capture failure')):
            self.capture(coordinator)._owner_cycle()
        self.assert_withdrawn(coordinator, 'owner_scope_unavailable')

    def test_a_session_mid_acp_compaction_is_pending_until_the_bound_then_a_gap(self):
        from engmem import coordinator as C
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        payload = {'surface': 'acp', 'operation_id': 'acp_open', 'operation': 'read', 'binding': {}}
        self.source.append(event='owner.coverage_intent', payload=payload)
        with self.assertRaises(C.OwnerRevisionPending) as pending:
            coordinator.sync('ses_epoch', str(self.source.root))
        self.assertEqual(str(pending.exception), 'owner_revision_pending:owner_acp_coverage_intent_unresolved')
        self.assert_kept(coordinator)
        self.capture(coordinator)._owner_cycle()
        self.assert_kept(coordinator)
        coordinator._pending['ses_epoch'] -= C.PENDING_GAP_S + 1
        result = coordinator.sync('ses_epoch', str(self.source.root))
        self.assertEqual(result['reason'], 'owner_revision_pending_expired:owner_acp_coverage_intent_unresolved')
        self.assert_withdrawn(coordinator, 'owner_revision_pending_expired:owner_acp_coverage_intent_unresolved')

    def test_a_compaction_that_starts_between_the_scope_read_and_the_fold_is_pending_too(self):
        from engmem import coordinator as C
        from engmem.scope import Scope
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        scope = Scope(**coordinator.store.admission('ses_epoch')['scope'])
        self.source.append(event='owner.coverage_intent', payload={'surface': 'acp', 'operation_id': 'acp_late', 'operation': 'read', 'binding': {}})
        with patch.object(coordinator, '_scope', return_value=scope):
            with self.assertRaises(C.OwnerRevisionPending):
                coordinator.sync('ses_epoch', str(self.source.root))
        self.assert_kept(coordinator)

    def test_a_compression_without_bound_acp_history_is_a_gap_at_once(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        self.source.append(event='session.context.compressed')
        result = coordinator.sync('ses_epoch', str(self.source.root))
        self.assertEqual(result['state'], 'GAP')
        self.assertEqual(coordinator.store.q('SELECT status FROM episodes')[0][0], 'deleted')

    def test_a_real_gap_is_still_a_gap_at_once(self):
        coordinator = self.coordinator(); self.admit_episode(coordinator)
        self.scope_current = False
        result = coordinator.sync('ses_epoch', str(self.source.root))
        self.assertEqual(result['state'], 'GAP')
        self.assertEqual(coordinator.store.q('SELECT status FROM episodes')[0][0], 'deleted')


if __name__ == '__main__':
    unittest.main()
