"""Core's obligation log as a read-only memory index (decision 2, 2026-10-19).

Each session.obligation.recorded entry of the verified owner journal becomes one REQUIREMENT_STATUS record with its
journal proof; recall reports the latest state Core recorded per obligation key, open first, with the user's statement
it tracks. Memory never derives or changes a state."""
import time
import unittest

from engmem.retrieval import Router, intents, choose_tier
from engmem.store import digest
from engmem.tests.test_capture_scheduling import CaptureScheduling


class RequirementIndex(CaptureScheduling):
    def add_obligation(self, sid, key, status, subject, actor='model', reason=None):
        snap = self.reader.values[sid]; rev = snap['watermark']['journal_revision'] + 1
        entry = {'event_type': 'session.obligation.recorded', 'revision': rev, 'event_seq': rev,
                 'event_id': f'evt_ob_{sid}_{rev}', 'sha256': digest(['ob', sid, rev]), 'observed_at_ms': 1000 + rev,
                 'trust_state': 'TRUSTED_POST_T0', 'scope_observation': {'status': 'ATTESTED', 'scope': self.scope.as_dict()},
                 'event': {'created': 1000 + rev, 'data': {'sessionID': sid, 'kind': 'transition', 'subject': subject,
                           'status': status, 'actor': actor, 'cause': 'tool', 'key': key, **({'reason': reason} if reason else {})}}}
        snap.setdefault('obligation_entries', []).append(entry)
        snap['watermark'].update(journal_revision=rev, journal_head_sha256=digest(['head', sid, rev]))
        snap['session']['time_updated'] += 1
        return entry

    def router(self):
        router = Router.__new__(Router)
        router.store, router.epoch = self.store, self.receipt
        return router

    def test_obligation_transitions_are_indexed_with_their_journal_proof(self):
        sid = 'ses_old_1'; subject = 'msg_' + sid + '_1'
        self.add_obligation(sid, 'tool:call_a:u0', 'waiting', subject)
        self.cap.cycle()
        self.add_obligation(sid, 'tool:call_a:u0', 'done', subject, reason='deployed and verified')
        self.cap.cycle()
        rows = [r for r in self.store.session_records(sid) if r['evidence_class'] == 'REQUIREMENT_STATUS']
        self.assertEqual([r['content']['status'] for r in sorted(rows, key=lambda r: r['owner_proof']['journal_revision'])], ['waiting', 'done'])
        for r in rows:
            self.assertEqual(r['authority_level'], 'OWNER_REPORTED')
            self.assertEqual(r['owner_proof']['owner_event_type'], 'session.obligation.recorded')
            self.assertTrue(self.store.record_trusted(r))
            self.assertFalse(r['independent'])  # a recorded 'done' is Core's state, not independent proof of the work
        self.assertEqual(self.store.admission(sid)['state'], 'CURRENT')

    def test_recall_reports_the_latest_state_core_recorded_open_first(self):
        self.add_obligation('ses_old_1', 'k1', 'done', 'msg_ses_old_1_1', reason='finished')
        self.add_obligation('ses_old_2', 'k2', 'open', 'msg_ses_old_2_1')
        self.cap.cycle()
        self.add_obligation('ses_old_1', 'k1', 'superseded', 'msg_ses_old_1_1', actor='user')
        self.cap.cycle()
        items = self.router().requirements(self.scope, time.time())
        states = [(i['session'], i['status']) for i, _ in items]
        self.assertEqual(states, [('ses_old_2', 'open'), ('ses_old_1', 'superseded')])
        first, refs = items[0]
        self.assertEqual(first['authority'], 'core_obligation_log')
        self.assertIn('public owner evidence ses_old_2', first['requirement'])
        self.assertEqual({r['evidence_class'] for r in refs}, {'REQUIREMENT_STATUS', 'USER_STATEMENT'})

    def test_a_scope_change_or_untrusted_entry_is_a_gap_not_an_index_record(self):
        entry = self.add_obligation('ses_old_3', 'k3', 'done', 'msg_ses_old_3_1')
        entry['trust_state'] = 'LEGACY_QUARANTINED'
        self.cap.cycle()
        self.assertEqual(self.store.admission('ses_old_3')['state'], 'GAP')
        self.assertEqual([r for r in self.store.session_records('ses_old_3') if r['evidence_class'] == 'REQUIREMENT_STATUS'], [])

    def test_an_unknown_obligation_shape_is_skipped_never_a_session_gap(self):
        entry = self.add_obligation('ses_old_4', 'k4', 'done', 'msg_ses_old_4_1')
        entry['event']['data'] = {'sessionID': 'ses_old_4', 'obligations': [{'id': 'x'}]}  # a future core shape
        self.cap.cycle()
        self.assertEqual(self.store.admission('ses_old_4')['state'], 'CURRENT')
        self.assertEqual(self.cap.coordinator.requirement_entries_skipped, 1)

    def test_backfill_dry_run_writes_nothing_apply_adds_once_and_repeats_are_empty(self):
        from engmem.requirement_backfill import run
        from engmem.privacy import Redactor
        from unittest.mock import patch
        self.add_obligation('ses_old_1', 'kb', 'done', 'msg_ses_old_1_1')
        self.add_obligation('ses_old_2', 'kc', 'waiting', 'msg_ses_old_2_1')
        # As before the index existed: capture moves past the transitions without indexing them.
        with patch.object(type(self.cap.coordinator), '_requirement_record', return_value=(None, 'owner_obligation_unrecognized')):
            self.cap.cycle()
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence WHERE evidence_class='REQUIREMENT_STATUS'")[0][0], 0)
        before = self.store.q("SELECT count(*) FROM evidence")[0][0]
        dry = run(self.cfg, store=self.store, reader=self.reader, redactor=Redactor(b'r' * 32))
        self.assertEqual((dry['transitions_seen'], dry['parsed'], dry['would_add'], dry['added']), (2, 2, 2, 0))
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence")[0][0], before)
        applied = run(self.cfg, apply=True, store=self.store, reader=self.reader, redactor=Redactor(b'r' * 32))
        self.assertEqual((applied['would_add'], applied['added']), (2, 2))
        again = run(self.cfg, apply=True, store=self.store, reader=self.reader, redactor=Redactor(b'r' * 32))
        self.assertEqual((again['would_add'], again['added'], again['already_indexed']), (0, 0, 2))
        self.assertEqual(self.store.admission('ses_old_1')['state'], 'CURRENT')

    def test_requirement_questions_route_to_recall(self):
        for q in ('还有什么没做', 'what is still outstanding?', '这个需求完成了吗'):
            self.assertIn('requirement', intents(q), q)
            self.assertEqual(choose_tier(intents(q), {'t1': 800, 't2': 2000, 't3': 4000}, 'auto')[0], 't2', q)
            # An explicit question gets room for the list (live smoke 2026-10-19: t2 held one of two open requirements).
            self.assertEqual(choose_tier(intents(q), {'t1': 800, 't2': 2000, 't3': 4000}, 'manual')[0], 't3', q)

    def test_requirement_items_are_compact_and_carry_no_per_item_note(self):
        self.add_obligation('ses_old_1', 'kx', 'waiting', 'msg_ses_old_1_1', reason='x' * 500)
        self.cap.cycle()
        item, refs = self.router().requirements(self.scope, time.time())[0]
        self.assertNotIn('note', item)
        self.assertLessEqual(len(item['reason']), 200)
        self.assertLessEqual(len(item.get('requirement', '')), 160)

    def test_a_lineage_lists_only_the_session_and_its_ancestors_requirements(self):
        """An automatic recall's requirements (2026-10-30): its own lineage, never every session sharing the scope."""
        self.add_obligation('ses_old_1', 'k1', 'open', 'msg_ses_old_1_1')
        self.add_obligation('ses_old_2', 'k2', 'waiting', 'msg_ses_old_2_1')
        self.add_obligation('ses_old_3', 'k3', 'open', 'msg_ses_old_3_1')
        self.cap.cycle()
        with self.store.tx() as db:  # ses_old_3 is a child of ses_old_2
            db.execute("UPDATE sessions SET parent_id='ses_old_2' WHERE session_id='ses_old_3'")
        router = self.router()
        self.assertEqual(router.lineage('ses_old_3'), {'ses_old_3', 'ses_old_2'})
        self.assertEqual(router.lineage('ses_unknown'), {'ses_unknown'})
        self.assertEqual(router.lineage(None), set())
        listed = lambda sessions: sorted(i['session'] for i, _ in router.requirements(self.scope, time.time(), sessions=sessions))
        self.assertEqual(listed(router.lineage('ses_old_3')), ['ses_old_2', 'ses_old_3'])
        self.assertEqual(listed(router.lineage('ses_old_2')), ['ses_old_2'])  # a parent does not inherit its child's
        self.assertEqual(listed(router.lineage('ses_old_4')), [])
        self.assertEqual(listed(set()), [])
        self.assertEqual(listed(None), ['ses_old_1', 'ses_old_2', 'ses_old_3'])  # manual: the whole scope
        with self.store.tx() as db:  # a parent cycle cannot loop
            db.execute("UPDATE sessions SET parent_id='ses_old_3' WHERE session_id='ses_old_2'")
        self.assertEqual(router.lineage('ses_old_3'), {'ses_old_3', 'ses_old_2'})


if __name__ == '__main__':
    unittest.main()
