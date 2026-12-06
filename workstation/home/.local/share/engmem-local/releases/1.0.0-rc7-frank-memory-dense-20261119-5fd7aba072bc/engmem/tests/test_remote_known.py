"""Real authenticated HTTP, the production reader and existing journal/privacy verifier."""
import hashlib
import json
import unittest

from engmem.bridge import reuse_verified_snapshots
from engmem.sources.owner import SUMMARY, OwnerExportError
from engmem.tests import test_remote_owner


class KnownExport(unittest.TestCase):
    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True
        self.source.session()
        self.source.append(row=self.source.row('public original 中文', mid='msg_original'))

    def read(self):
        return self.remote.snapshot('ses_epoch', SUMMARY)

    def test_background_replay_lock_cannot_outlive_a_recall_deadline(self):
        import threading
        import time
        from engmem import bridge
        bridge.bound_owner_reads(self.remote)
        held, release = threading.Event(), threading.Event()
        def hold():
            with self.remote._remote_lock:
                held.set(); release.wait(1)
        thread = threading.Thread(target=hold); thread.start(); self.assertTrue(held.wait(1))
        try:
            started = time.monotonic(); bridge._recall_deadline.at = started + .04
            with self.assertRaises(TimeoutError): self.remote.session_directory('ses_epoch')
            self.assertLess(time.monotonic() - started, .25)
            self.assertFalse(release.is_set())
        finally:
            bridge._recall_deadline.at = None; release.set(); thread.join()
        self.assertEqual(self.remote.session_directory('ses_epoch'), str(self.source.root))

    def test_session_directory_point_read_observes_changes_and_deletion(self):
        from engmem.sources.opencode import ExportError
        self.assertEqual(self.remote.session_directory('ses_epoch'), str(self.source.root))
        self.source.db.execute("UPDATE session_v2 SET directory='/changed' WHERE id='ses_epoch'")
        self.source.db.commit()
        self.assertEqual(self.remote.session_directory('ses_epoch'), '/changed')
        self.source.db.execute("DELETE FROM session_v2 WHERE id='ses_epoch'"); self.source.db.commit()
        with self.assertRaises(ExportError) as error: self.remote.session_directory('ses_epoch')
        self.assertEqual(error.exception.status, 404)

    def test_probe_incomplete_or_wrong_session_never_attests_snapshot_or_directory(self):
        for transform in (lambda rows: [], lambda rows: rows * 2,
                          lambda rows: [{**rows[0], 'session_id': 'ses_other'}],
                          lambda rows: [{**rows[0], 'session': {**rows[0]['session'], 'id': 'ses_other'}}]):
            self.probe_transform = transform
            self.assertIsNone(self.remote.snapshot_probe(['ses_epoch']))
            with self.assertRaises(OwnerExportError): self.remote.session_directory('ses_epoch')

    def test_journal_cache_churn_does_not_evict_current_row_bytes(self):
        self.remote.body_cache_bytes = 2500
        raw = 'row' * 130
        self.remote._remember_body(('row', 'ses_epoch', 'msg_hot'), raw)
        for index in range(12):
            self.remote._remember_body(('kv', 'ses_epoch', 'entry_' + str(index)), 'kv' * 200)
        self.assertIn(('row', 'ses_epoch', 'msg_hot'), self.remote._bodies)
        self.assertIn(hashlib.sha256(raw.encode()).hexdigest(), self.remote._known('ses_epoch')['data'])
        self.assertLessEqual(self.remote._body_bytes, self.remote.body_cache_bytes)

    def test_journal_admission_cannot_displace_a_cache_full_of_current_rows(self):
        self.remote.body_cache_bytes = 2500
        for index in range(2): self.remote._remember_body(('row', 'ses_epoch', str(index)), 'r' * 400)
        before = set(self.remote._bodies)
        self.remote._remember_body(('kv', 'ses_epoch', 'entry'), 'k' * 400)
        self.assertEqual(set(self.remote._bodies), before)

    def projection(self, session, rows):
        self.remote._projection_rows = {session['id']: {r['id']: hashlib.sha256(json.dumps(r['data'], ensure_ascii=False).encode()).hexdigest() for r in rows}}
        expected = hashlib.sha256(json.dumps({'session': session, 'messages': rows}, ensure_ascii=False,
                                            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.assertEqual(self.remote.projection_digest(session, rows), expected)

    def test_projection_prefix_reuses_rows_when_only_session_metadata_changes(self):
        rows = [dict(id='msg_' + str(n), session_id='ses_projection', seq=n, type='user', data={'text': '中文 🐈 ' * 50}) for n in range(20)]
        session = {'id': 'ses_projection', 'time_updated': 0}
        self.projection(session, rows)
        count = self.remote.transport_stats['projection_hashed_rows']
        for n in range(1, 6):
            session['time_updated'] = n; self.projection(session, rows)
        self.assertEqual(self.remote.transport_stats['projection_hashed_rows'], count)
        self.assertEqual(self.remote.transport_stats['projection_reused_rows'], 100)

    def test_projection_prefix_observes_append_edit_delete_and_reorder(self):
        import copy
        rows = [dict(id='msg_' + str(n), session_id='ses_projection', seq=n, type='user', data={'text': '中文 ' + str(n), 'number': 1.25}) for n in range(5)]
        session = {'id': 'ses_projection', 'metadata': None}
        self.projection(session, rows)
        for changed in (rows + [dict(id='new', session_id='ses_projection', seq=6, type='idle', data=None)],
                        [*rows[:-1], {**rows[-1], 'data': {'text': 'same-length different bytes'}}],
                        rows[:2] + rows[3:], list(reversed(rows)), []):
            self.projection(session, copy.deepcopy(changed))
        self.projection(session, rows)

    def test_projection_prefix_storage_is_bounded_and_clears_on_owner_reset(self):
        for index in range(70):
            sid = 'ses_projection_' + str(index)
            rows = [dict(id='m' + str(n), session_id=sid, seq=n, data={}) for n in range(160)]
            self.projection({'id': sid}, rows)
        self.assertLessEqual(len(self.remote._projection_digests), 64)
        self.assertLessEqual(sum(entry[2] for entry in self.remote._projection_digests.values()), 8 * 1024 * 1024)
        self.remote._clear_bodies(); self.assertFalse(self.remote._projection_digests)

    def test_warm_reads_reuse_exact_bytes_and_send_known_on_main_and_rows(self):
        first = self.read(); size = self.remote.transport_stats['bytes']
        self.requests.clear(); second = self.read()
        self.assertEqual(first['watermark'], second['watermark'])
        self.assertEqual(first['message_rows'], second['message_rows'])
        self.assertTrue(second['privacy_complete'])
        self.assertGreater(self.remote.transport_stats['body_hits'], 0)
        self.assertTrue(any(r.get('v2', {}).get('known', {}).get('kv') for r in self.requests))
        self.assertTrue(any('rows_after' in r.get('v2', {}) and r['v2'].get('known', {}).get('data') for r in self.requests))
        self.assertFalse(any('slice' in r.get('v2', {}) for r in self.requests))
        self.assertLess(self.remote.transport_stats['bytes'] - size, size)

    def test_changed_row_and_private_revision_are_seen_after_warming(self):
        first = self.read()
        self.source.append(row=self.source.row('/private changed owner policy', mid='msg_original'))
        result = self.read()
        self.assertIn('/private changed owner policy', json.dumps(result['privacy_inputs']))
        self.assertNotEqual(first['watermark'], result['watermark'])

    def test_empty_or_tiny_cache_preserves_correctness(self):
        first = self.read()
        self.remote._clear_bodies(); self.remote.body_cache_bytes = 64
        second = self.read()
        self.assertEqual(first['watermark'], second['watermark'])
        self.assertEqual(len(self.remote._bodies), 0)

    def test_owner_restart_clears_old_bodies_and_requalifies_current_raw_content(self):
        self.read(); self.assertTrue(self.remote._bodies)
        self.owner['process']['pid'] += 1
        self.owner['epoch']['id'] = 'ownerepoch_' + 'e' * 64
        self.remote._identity()
        self.assertEqual(len(self.remote._bodies), 0)
        self.assertTrue(self.read()['privacy_complete'])

    def test_v2_owner_without_known_keeps_paging_after_400(self):
        first = self.read(); self.reject_known = True; self.requests.clear()
        second = self.read()
        self.assertEqual(first['watermark'], second['watermark'])
        self.assertIs(self.remote._known_supported, False)
        self.assertIs(self.remote._v2, True)

    def test_outputs_reused_only_from_current_server_descriptors(self):
        import base64
        content = b'fixture immutable output'
        entry = {'path': '/remote/tool-output/fixture', 'sha256': hashlib.sha256(content).hexdigest(),
                 'bytes': len(content), 'content_base64': base64.b64encode(content).decode()}
        self.supplemental = {'full_outputs': [entry]}
        self.read(); self.requests.clear(); self.read()
        self.assertTrue(any(r.get('v2', {}).get('known', {}).get('outputs') for r in self.requests))
        metadata = {'outputPath': entry['path'], 'outputReceipt': {'version': 1, 'sha256': entry['sha256'], 'bytes': len(content)}}
        self.assertEqual(self.remote.recover_full_output(metadata)['content_bytes'], content)
        self.supplemental = {'full_outputs': []}
        self.read()
        with self.assertRaisesRegex(OwnerExportError, 'full_output_unavailable'):
            self.remote.recover_full_output(metadata)

    def test_stub_must_match_resource_digest_and_size(self):
        self.read()
        key = next(key for key in self.remote._bodies if key[0] == 'row')
        cached = self.remote._bodies[key]
        with self.assertRaises(OwnerExportError):
            self.remote._body_or_slices(key[0], key[1], key[2], {'sha256': cached[0], 'bytes': -1}, {})
        other = self.remote._bodies.pop(key)
        self.remote._bodies[('row', 'ses_other', key[2])] = other
        self.requests.clear(); self.read()
        self.assertTrue(self.remote.scope_current(self.source.obs))

    def test_snapshot_cache_does_not_reuse_revoked_filesystem_scope_with_unchanged_probe(self):
        reuse_verified_snapshots(self.remote)
        self.read(); self.read()
        old = self.remote.probe(['ses_epoch'])
        self.scope_current = False
        self.assertEqual(old, self.remote.probe(['ses_epoch']))
        self.assertIsNone(self.remote.snapshot_probe(['ses_epoch']))
        self.assertFalse(self.read()['privacy_complete'])

    def test_cached_parent_still_observes_new_privacy_revision(self):
        self.source.session('ses_child', parent='ses_epoch')
        self.source.append(sid='ses_child', row=self.source.row('child public', sid='ses_child'))
        for _ in range(2): self.remote.snapshot('ses_child', SUMMARY)
        self.source.append(row=self.source.row('/private parent changed', mid='msg_original'))
        child = self.remote.snapshot('ses_child', SUMMARY)
        self.assertIn('/private parent changed', json.dumps(child['privacy_inputs']))

    def test_projection_digest_cache_equals_fresh_local_hash_after_every_raw_change(self):
        for text in ('first 中文', 'second same-size', 'third same-size', 'last 🐈'):
            self.source.append(row=self.source.row(text, mid='msg_original'))
            expected = self.source.reader.snapshot('ses_epoch')['watermark']['projection_sha256']
            for _ in range(2):
                self.assertEqual(self.read()['watermark']['projection_sha256'], expected)


class KnownPrivacy(unittest.TestCase):
    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode
    assert_withdrawn = test_remote_owner.RemoteOwnerEpochTests.assert_withdrawn

    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True
        self.probe_endpoint = True

    def test_capture_reobserves_unchanged_scope_with_fresh_probe_without_exporting_raw_history(self):
        c = self.coordinator(); self.admit_episode(c); self.requests.clear()
        self.assertEqual(c._scope(str(self.source.root), 'ses_epoch').as_dict(), self.source.scope)
        self.assertEqual(self.requests, [])
        self.assertEqual(c._scope_probe_reused, 1)
        self.scope_current = False
        with self.assertRaises(OwnerExportError): c._scope(str(self.source.root), 'ses_epoch')
        self.assertFalse(self.requests, 'a fresh negative scope attestation rejects without transferring history')

    def test_initial_negative_scope_probe_never_exports_the_unadmitted_history(self):
        c = self.coordinator(); self.scope_current = False; self.requests.clear()
        with self.assertRaises(OwnerExportError): c._scope(str(self.source.root), 'ses_epoch')
        self.assertFalse(self.requests)
        self.assertEqual(c._scope_probe_denied, 1)
        self.assertIsNone(c.store.admission('ses_epoch'))

    def test_missing_scope_flag_retains_exact_verification_on_older_owners(self):
        c = self.coordinator(); self.admit_episode(c); self.scope_current = False; self.requests.clear()
        def old_probe(rows):
            for row in rows: row.pop('scope_current', None)
            return rows
        self.probe_transform = old_probe
        with self.assertRaises(OwnerExportError): c._scope(str(self.source.root), 'ses_epoch')
        self.assertTrue(self.requests)

    def test_periodic_replay_preserves_remote_project_label_and_episode_revision(self):
        c = self.coordinator(); self.admit_episode(c)
        before = [tuple(row) for row in c.store.q('SELECT episode_id,revision,doc_json FROM episodes')]
        deliveries = c.store.q('SELECT count(*) FROM deliveries')[0][0]
        self.assertEqual(c._scope(str(self.source.root), 'ses_epoch').project_label, self.source.scope['project_id'])
        c._admitted['ses_epoch']['at'] -= c.cfg['capture']['full_resync_seconds'] + 1
        self.assertEqual(c.sync('ses_epoch', str(self.source.root))['path'], 'replayed')
        self.assertEqual([tuple(row) for row in c.store.q('SELECT episode_id,revision,doc_json FROM episodes')], before)
        self.assertEqual(c.store.q('SELECT count(*) FROM deliveries')[0][0], deliveries)

    def test_capture_fast_scope_keeps_periodic_full_replay(self):
        c = self.coordinator(); self.admit_episode(c); self.requests.clear()
        c._admitted['ses_epoch']['at'] -= c.cfg['capture']['full_resync_seconds'] + 1
        result = c.sync('ses_epoch', str(self.source.root))
        self.assertEqual(result['path'], 'replayed')
        self.assertTrue(self.requests)

    def test_parent_privacy_change_cannot_hide_behind_capture_scope_probe(self):
        c = self.coordinator()
        self.source.session('ses_parent'); self.source.append(sid='ses_parent', row=self.source.row('public parent', sid='ses_parent'))
        self.source.session('ses_epoch', parent='ses_parent')
        self.source.append(row=self.source.row('public child', mid='msg_user'))
        idle = self.source.row('', mid='msg_idle', kind='idle', outcome='success'); idle['seq'] = 2
        self.source.append(row=idle)
        self.assertTrue(c.sync('ses_epoch', str(self.source.root))['allowed'])
        # The first commit learns ancestry; the next binds its complete probe.
        self.assertTrue(c.sync('ses_epoch', str(self.source.root))['allowed'])
        self.requests.clear(); c._scope(str(self.source.root), 'ses_epoch'); self.assertEqual(self.requests, [])
        self.source.append(sid='ses_parent', row=self.source.row('/private parent changed', sid='ses_parent'))
        c._scope(str(self.source.root), 'ses_epoch'); self.assertTrue(self.requests)
        self.assertFalse(c.sync('ses_epoch', str(self.source.root))['allowed'])
        self.assertEqual(c.store.q('SELECT status FROM episodes')[0][0], 'deleted')

    test_private_revision_withdraws = test_remote_owner.RemoteOwnerEpochTests.test_remote_current_to_private_withdraws_existing_episode_without_local_scope
    test_terminal_deletion_withdraws = test_remote_owner.RemoteOwnerEpochTests.test_remote_current_to_terminal_delete_uses_verified_last_scope_and_withdraws



class CombinedFreshFence(unittest.TestCase):
    """Real HTTP journal and real canonical admission, with a controlled provider race."""
    coordinator = test_remote_owner.RemoteOwnerEpochTests.coordinator
    admit_episode = test_remote_owner.RemoteOwnerEpochTests.admit_episode

    def setUp(self):
        from engmem import bridge
        from unittest.mock import Mock
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export = True; self.probe_endpoint = True
        c = self.coordinator(); self.admit_episode(c)
        self.b = bridge.Bridge.__new__(bridge.Bridge)
        self.b.cfg = c.cfg; self.b.epoch = c.epoch; self.b.store = c.store
        self.b.cfg['retrieval']['auto_recall_directories'] = [str(self.source.root)]
        self.b.owner = bridge.reuse_verified_snapshots(bridge.bound_owner_reads(self.remote))
        self.b.api = Mock(); self.b.api.session.side_effect = AssertionError('separate session read')
        self.b.refresh_config = lambda: None
        self.b.router = Mock(); self.b.router.prestart_code.return_value = None
        self.b.router.frame.return_value = ({'status': 'available', 'sources': []}, {})
        self.body = {'session_id': 'ses_epoch', 'directory': str(self.source.root), 'query': 'Earlier verified memory', 'mode': 'auto'}
        for _ in range(2): self.b.owner.scope_snapshot('candidate', str(self.source.root), 'ses_epoch')
        self.probes = 0

    def test_one_fresh_snapshot_per_boundary_binds_directory_scope_and_exact_proof(self):
        result, metrics = self.b.recall(self.body)
        self.assertEqual(result['status'], 'available')
        self.assertEqual(self.probes, 2)
        self.assertEqual(metrics['trace'].attrs['cache_hits'], 2)
        self.b.api.session.assert_not_called()

    def test_privacy_revision_during_retrieval_withdraws_the_frame(self):
        def retrieve(*args, **kwargs):
            self.source.append(row=self.source.row('/private changed policy', mid='msg_user'))
            return {'status': 'available', 'sources': []}, {}
        self.b.router.frame.side_effect = retrieve
        result, _ = self.b.recall(self.body)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'owner_or_privacy_changed_during_retrieval')

    def test_filesystem_revocation_during_retrieval_withdraws_the_frame(self):
        def retrieve(*args, **kwargs):
            self.scope_current = False
            return {'status': 'available', 'sources': []}, {}
        self.b.router.frame.side_effect = retrieve
        result, _ = self.b.recall(self.body)
        self.assertEqual(result['status'], 'unavailable')

    def test_wrong_directory_never_reaches_provider(self):
        self.b.cfg['retrieval']['auto_recall_owner_scopes'] = True
        self.body['directory'] = '/foreign'
        result, _ = self.b.recall(self.body)
        self.assertEqual(result['status'], 'unavailable')
        self.b.router.frame.assert_not_called()

if __name__ == '__main__':
    unittest.main()
