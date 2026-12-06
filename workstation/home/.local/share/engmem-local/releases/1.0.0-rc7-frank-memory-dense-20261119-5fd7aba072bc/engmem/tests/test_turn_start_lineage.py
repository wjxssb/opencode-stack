"""Turn-start admission of a child or forked session (2026-10-20): a subagent's or an inline review's session recalls
memory committed before its turn, with every ancestor's journal after that ancestor's own committed cursor judged by
the same rules (continuation, trusted upserts in the scope, nothing private, no revision of its user messages).

Live evidence before the change: every recall from a child session on 2026-10-20 (46 automatic, 4 manual, 13
sessions) was denied with turn_start_lineage_has_ancestors and then timed out in the capture wait, because the parent,
blocked on the subagent call, kept appending and capture never settled the lineage.
"""
import copy
import json
import unittest

from engmem.tests.test_turn_start import Fixture, Fold, FoldOwner, SID, head, text
from engmem import turn_start

PARENT = 'ses_parent'


class LineageOwner(FoldOwner):
    """The bridge's reader for a child session: one summary read; each session's fold holds its own journal."""
    parents = None

    def _cached_fold(self, sid):
        if sid == SID:
            return super()._cached_fold(sid)
        mutations = (self.parents or {}).get(sid)
        if mutations is None:
            return None
        records = [(m['owner_proof']['journal_revision'], 0,
                    {'revision': m['owner_proof']['journal_revision'], 'sha256': head(m['owner_proof']['journal_revision']),
                     'previous_sha256': head(m['owner_proof']['journal_revision'] - 1),
                     'message_mutations': [{'row_json': json.dumps(m['row'])}]}, [copy.deepcopy(m)], [])
                   for m in mutations]
        return Fold(records[-self.keep:] if self.keep else records)


class ChildSession(Fixture):
    OWNER = LineageOwner

    def setUp(self):
        super().setUp()
        self.prev, self.prows, self.pmut = 0, {}, []
        self.owner.parents = {PARENT: self.pmut}
        self.snap['ancestors'] = [{'session_id': PARENT, 'gaps': [], 'trust_state': 'TRUSTED_POST_T0', 'deleted': False,
                                   'watermark': {'journal_revision': 0, 'journal_head_sha256': None},
                                   'scope_observation': {'status': 'ATTESTED', 'scope': self.scope.as_dict(),
                                                         'observed_at': 1}}]

    def padd(self, mid, kind, data=None, op='upsert', scope=None, trust='TRUSTED_POST_T0'):
        """One entry of the parent's owner journal (as Fixture.add for the child)."""
        self.prev += 1
        rev, prior = self.prev, self.prows.get(mid)
        if op == 'delete':
            row = prior
        else:
            seq = prior['seq'] if prior else 1 + max([r['seq'] for r in self.prows.values()], default=0)
            row = {'id': mid, 'session_id': PARENT, 'type': kind, 'seq': seq, 'time_created': 1000 + rev,
                   'time_updated': 1000 + rev, 'data': {'time': {'created': 1000 + rev}, **(data or {})}}
        proof = {'journal_revision': rev, 'journal_head_sha256': head(rev), 'scope': scope or self.scope.as_dict()}
        mutation = {'op': op, 'message_id': mid, 'row': row, 'owner_proof': proof, 'trust_status': trust}
        if prior is not None and op == 'upsert':
            mutation['prior_source_hash'] = 'x' * 64
        self.pmut.append(mutation)
        if op == 'delete':
            self.prows.pop(mid)
        else:
            self.prows[mid] = row
        ancestor = self.snap['ancestors'][0]
        ancestor['watermark'] = {'journal_revision': rev, 'journal_head_sha256': head(rev)}
        ancestor['scope_observation']['observed_at'] = 1 + rev

    def pcapture(self, state='CURRENT'):
        """The parent committed by capture at its current revision (cursor and admission in one transaction)."""
        with self.store.tx() as db:
            self.store.set_admission(db, PARENT, self.scope.as_dict(), 'r' * 64, 2, state, 'test',
                                     trust_epoch_id=self.receipt['epoch_id'])
            self.store.set_stream(db, 'owner:' + PARENT,
                                  {'journal_revision': self.prev, 'journal_head_sha256': head(self.prev)}, {})

    def spawn(self):
        """The parent asks for a subagent and keeps streaming that call; the child receives its task."""
        self.padd('msg_puser_1', 'user', {'text': 'Fix the parser and get it reviewed'})
        self.padd('msg_pa_1', 'assistant', text('Delegating the review.'))
        self.pcapture()
        self.padd('msg_pa_1', 'assistant', text('Delegating the review. [subagent running]'))
        self.padd('msg_pa_1', 'assistant', text('Delegating the review. [subagent still running]'))
        self.turn(1, 'Review the parser change')

    def test_a_subagent_recalls_while_its_parent_streams_the_call(self):
        self.spawn()
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual(result['reason'], 'turn_start_snapshot')
        # The re-check after retrieval: the parent appending more is progress, not invalidation.
        recheck = dict(cursor=result['cursor'], identity=result['identity'])
        self.padd('msg_pa_1', 'assistant', text('Delegating the review. [subagent tool call output arriving]'))
        self.assertTrue(self.admit(**recheck)['allowed'])

    def test_a_parent_never_captured_is_judged_from_its_first_entry(self):
        self.padd('msg_puser_1', 'user', {'text': 'Plan the release'})
        self.padd('msg_pa_1', 'assistant', text('Delegating.'))
        self.turn(1, 'Research the options')
        self.assertTrue(self.admit()['allowed'])
        self.padd('msg_puser_2', 'user', {'text': '/private from here on'})
        self.assertEqual(self.admit()['reason'], 'private_conversation_lineage')

    def test_the_parent_journal_rules_deny(self):
        cases = [
            (lambda: self.padd('msg_puser_2', 'user', {'text': '/private from here on'}), 'QUARANTINED',
             'private_conversation_lineage'),
            (lambda: self.padd('msg_puser_1', 'user', op='delete'), 'LAGGING', 'turn_start_ancestor_delta_not_append_only'),
            (lambda: self.padd('msg_puser_1', 'user', {'text': 'Edited request'}), 'LAGGING',
             'turn_start_ancestor_history_revised'),
            (lambda: self.padd('msg_pa_2', 'assistant', text('x'), trust='LEGACY_QUARANTINED'), 'LAGGING',
             'turn_start_ancestor_delta_untrusted'),
            (lambda: self.padd('msg_pa_2', 'assistant', text('x'), scope={**self.scope.as_dict(), 'branch': 'other'}),
             'LAGGING', 'turn_start_ancestor_delta_scope_changed'),
            (lambda: self.pcapture('LAGGING'), 'LAGGING', 'turn_start_ancestor_not_current'),
            (lambda: setattr(self.owner, 'keep', 1), 'LAGGING', 'turn_start_ancestor_delta_not_cached'),
            (lambda: self.snap['ancestors'][0]['watermark'].update(journal_head_sha256='f' * 64), 'UNAVAILABLE',
             'turn_start_ancestor_delta_not_cached'),
        ]
        for change, state, reason in cases:
            with self.subTest(reason=reason):
                saved = copy.deepcopy((self.snap, self.prev, self.prows, self.pmut, self.owner.keep))
                self.spawn()
                self.assertTrue(self.admit()['allowed'])
                change()
                result = self.admit()
                self.assertEqual((result['allowed'], result['reason']), (False, reason), result)
                # restore the fixture for the next case
                self.snap.clear(); self.snap.update(saved[0]); self.prev, self.prows = saved[1], saved[2]
                self.pmut[:] = saved[3]; self.owner.keep = saved[4]
                self.rev, self.rows = 0, {}; self.snap['mutations'] = []
                with self.store.tx() as db:
                    db.execute('DELETE FROM admission'); db.execute('DELETE FROM streams')

    def test_a_parent_cursor_beyond_its_head_or_a_broken_chain_denies(self):
        self.spawn()
        with self.store.tx() as db:
            self.store.set_stream(db, 'owner:' + PARENT, {'journal_revision': self.prev + 5, 'journal_head_sha256': 'a' * 64}, {})
        self.assertEqual(self.admit()['reason'], 'turn_start_ancestor_journal_regressed')
        with self.store.tx() as db:
            self.store.set_stream(db, 'owner:' + PARENT, {'journal_revision': self.prev, 'journal_head_sha256': 'b' * 64}, {})
        self.assertEqual(self.admit()['reason'], 'turn_start_ancestor_journal_chain_broken')

    def test_the_child_rules_still_apply_and_lineage_is_identity(self):
        self.spawn()
        first = self.admit()
        self.assertTrue(first['allowed'], first)
        recheck = dict(cursor=first['cursor'], identity=first['identity'])
        self.turn(2, '[private] about my health')
        self.assertEqual(self.admit()['state'], 'QUARANTINED')
        self.snap['mutations'].pop(); self.snap['privacy_inputs'].pop(); self.rev -= 1
        self.rows.pop('msg_user_2'); self.snap['watermark'].update(journal_revision=self.rev, journal_head_sha256=head(self.rev))
        self.assertTrue(self.admit(**recheck)['allowed'])
        self.snap['ancestors'].append({**copy.deepcopy(self.snap['ancestors'][0]), 'session_id': 'ses_grandparent'})
        self.assertEqual(self.admit(**recheck)['reason'], 'turn_start_owner_identity_changed')

    def race(self, sid):
        """capture.coordinator._sync's raced first capture: a LAGGING admission, a gap, no cursor."""
        with self.store.tx() as db:
            self.store.set_admission(db, sid, self.scope.as_dict(), 'r' * 64, 2, 'LAGGING', 'owner_changed_during_capture',
                                     trust_epoch_id=self.receipt['epoch_id'])
            self.store.add_gap(db, 'owner:' + sid, {'code': 'owner_changed_during_capture', 'state': 'LAGGING',
                                                     'epoch_id': self.receipt['epoch_id']})

    def test_a_raced_first_capture_is_no_snapshot(self):
        # Live 2026-10-20 (probe 6): the running child's first capture raced its parent for ~100 s; every recall denied.
        self.spawn()
        self.race(SID)
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual(result['as_of_journal_revision'], 0)
        self.turn(2, '[private] about my health')
        self.assertEqual(self.admit()['reason'], 'private_conversation_lineage')

    def test_a_raced_capture_after_a_commit_or_another_lagging_reason_still_denies(self):
        self.spawn()
        self.assertEqual(self.capture()['state'], 'CURRENT')
        self.turn(2, 'Next step')
        self.race(SID)  # a commit exists: the LAGGING row stands
        self.assertEqual(self.admit()['reason'], 'owner_changed_during_capture')
        with self.store.tx() as db:
            db.execute('DELETE FROM streams'); db.execute('DELETE FROM admission')
            self.store.set_admission(db, SID, self.scope.as_dict(), 'r' * 64, 2, 'LAGGING', 'capture_behind',
                                     trust_epoch_id=self.receipt['epoch_id'])
        self.assertEqual(self.admit()['reason'], 'capture_behind')

    def test_a_parent_whose_first_capture_raced_is_judged_from_its_first_entry(self):
        self.padd('msg_puser_1', 'user', {'text': 'Plan the release'})
        self.padd('msg_pa_1', 'assistant', text('Delegating.'))
        self.race(PARENT)
        self.turn(1, 'Research the options')
        self.assertTrue(self.admit()['allowed'])

    def test_a_snapshot_this_recall_already_read_is_used_without_another_owner_read(self):
        # 2026-10-20: an active large session was read up to four times per recall, each a fresh material request.
        self.spawn()
        snap = self.owner.snapshot(SID, None)
        reads = self.owner.reads
        given = turn_start.admission(self.owner, self.store, self.privacy, SID, self.scope, self.receipt, snapshot=snap)
        self.assertEqual(self.owner.reads, reads)  # no owner read
        self.assertEqual(given, self.admit())  # the same verdict as reading it here
        self.padd('msg_puser_2', 'user', {'text': '/private from here on'})  # judged on the snapshot handed over...
        stale = copy.deepcopy(snap)
        self.assertTrue(turn_start.admission(self.owner, self.store, self.privacy, SID, self.scope, self.receipt, snapshot=stale)['allowed'])
        self.assertEqual(self.admit()['reason'], 'private_conversation_lineage')  # ...and the next read sees the change

    def test_a_reader_without_a_fold_cache_keeps_the_exact_path(self):
        self.spawn()
        plain = Fixture.OWNER(self.snap)
        result = turn_start.admission(plain, self.store, self.privacy, SID, self.scope, self.receipt)
        self.assertEqual(result['reason'], 'turn_start_lineage_has_ancestors')

    def test_an_ancestor_gap_or_tombstone_is_never_admitted(self):
        self.spawn()
        self.snap['ancestors'][0]['gaps'] = [{'code': 'ancestor_tombstoned'}]
        self.assertFalse(self.admit()['allowed'])


if __name__ == '__main__':
    unittest.main()
