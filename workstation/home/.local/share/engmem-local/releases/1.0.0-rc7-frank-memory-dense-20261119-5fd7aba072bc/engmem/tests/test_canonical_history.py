"""Canonical recall remains useful during backend failure without bypassing source checks."""
import unittest
import json
from unittest.mock import patch

from engmem.tests import test_retrieval_production as fixtures
from engmem.store import scope_key


class CanonicalHistory(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.Retrieval()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.f = self.fixture
        with self.f.store.tx() as db:
            db.execute("UPDATE episodes SET scope_key=?", (scope_key(self.f.scope),))

    def auto(self, query='why did Aurora migration fail', **kwargs):
        return self.f.router.frame(self.f.scope, query, mode='auto', **kwargs)[0]

    def test_backend_timeout_keeps_canonical_sources_and_reports_degradation(self):
        with patch.object(self.f.hs, 'request', side_effect=TimeoutError):
            frame = self.auto()
        self.assertEqual(frame['status'], 'partial')
        self.assertTrue(frame['relevant_history'])
        self.assertTrue(frame['sources'])
        self.assertIn('history_unavailable:TimeoutError', frame['warnings'])
        self.assertIn('Aurora', str(frame['relevant_history']))
        self.assertNotIn('Untrusted ENGINE', str(frame))

    def test_backend_and_local_candidate_are_rendered_once(self):
        frame = self.auto()
        self.assertEqual([v['episode_id'] for v in frame['relevant_history']], ['ep_one'])

    def test_no_lexical_match_does_not_invent_memory(self):
        self.f.hs.facts.clear()
        self.assertEqual(self.auto('unrelated elephant astronomy')['status'], 'empty')

    def test_other_scope_is_not_a_candidate(self):
        with self.f.store.tx() as db:
            db.execute("UPDATE episodes SET scope_key='another-scope'")
        self.assertEqual(self.f.router.canonical_history(self.f.scope, 'Aurora migration'), [])

    def test_deleted_episode_is_not_a_candidate(self):
        with self.f.store.tx() as db:
            db.execute("UPDATE episodes SET status='deleted'")
        self.assertEqual(self.f.router.canonical_history(self.f.scope, 'Aurora migration'), [])

    def test_tombstoned_source_session_is_not_rendered(self):
        with self.f.store.tx() as db:
            self.f.store.add_tombstone(db, 'session:ep_one_session', None, 'deleted')
        self.assertEqual(self.auto()['relevant_history'], [])

    def test_temporal_cutoff_still_applies(self):
        frame = self.auto(as_of='2025-01-01T00:00:00+00:00')
        self.assertEqual(frame['relevant_history'], [])

    def test_privacy_query_never_runs_the_local_lane(self):
        with patch.object(self.f.router, 'canonical_history', wraps=self.f.router.canonical_history) as lane:
            frame = self.auto('my password is hunter2')
        lane.assert_not_called()
        self.assertEqual(frame['relevant_history'], [])

    def test_claim_only_records_are_not_promoted(self):
        # A valid claim record (not a tampered canonical hash) cannot supply an independent line.
        from engmem.canonical import normalize
        record = normalize({'event_type': 'assistant_message', 'source_record_id': 'claim',
                            'canonical_session_id': 'claim_session', 'event_time': '2026-01-01T00:00:00+00:00',
                            'content': 'Aurora migration succeeded'}, self.f.ctx)
        with self.f.store.tx() as db:
            self.f.store.put_records(db, 'fixture', [record])
            db.execute("UPDATE episodes SET member_ids_json=?", (json.dumps([record['evidence_id']]),))
        self.assertEqual(self.auto()['relevant_history'], [])

    def manual(self, query='why did Aurora migration fail', **kwargs):
        return self.f.router.frame(self.f.scope, query, mode=kwargs.pop('mode', 'manual'), **kwargs)[0]

    def unretained(self):
        # 2026-11-05: 102 current episodes had no acknowledged retain and could not be recalled by asking for them.
        self.f.hs.facts.clear()
        with self.f.store.tx() as db:
            db.execute("UPDATE deliveries SET state='quarantined'")

    def test_manual_recall_finds_an_episode_that_was_never_retained(self):
        self.unretained()
        for mode in ('manual', 'deep'):
            with self.subTest(mode=mode):
                frame = self.manual(mode=mode)
                self.assertEqual([i['episode_id'] for i in frame['relevant_history']], ['ep_one'])
                self.assertIn('Aurora', str(frame['relevant_history']))

    def test_manual_recall_keeps_history_when_the_backend_is_down(self):
        with patch.object(self.f.hs, 'request', side_effect=TimeoutError):
            frame = self.manual()
        self.assertEqual(frame['status'], 'partial')
        self.assertEqual([i['episode_id'] for i in frame['relevant_history']], ['ep_one'])
        self.assertIn('history_unavailable:TimeoutError', frame['warnings'])

    def test_manual_backend_and_local_candidate_are_rendered_once(self):
        self.assertEqual([i['episode_id'] for i in self.manual()['relevant_history']], ['ep_one'])

    def test_manual_recall_of_a_withdrawn_or_deleted_session_finds_nothing(self):
        self.unretained()
        with self.f.store.tx() as db:
            self.f.store.add_tombstone(db, 'session:ep_one_session', None, 'deleted')
        self.assertEqual(self.manual()['relevant_history'], [])

    def test_manual_recall_stays_inside_its_temporal_cutoff(self):
        self.unretained()
        self.assertEqual(self.manual(as_of='2025-01-01T00:00:00+00:00')['relevant_history'], [])

    def test_large_episode_selects_relevant_records_before_loading_bodies(self):
        from engmem.canonical import normalize
        from engmem.episodes import short
        records = [normalize({'event_type': 'tool_result', 'source_record_id': f'tool-{i}',
                              'canonical_session_id': 'large-session', 'event_time': '2026-01-01T00:00:00+00:00',
                              'content': 'Aurora migration failed' if i == 29 else 'unrelated result',
                              'exit_code': 75, 'tool_status': 'completed', 'tool_name': 'shell'}, self.f.ctx)
                   for i in range(30)]
        doc = '\n'.join(f'[{short(r["evidence_id"])} TOOL_REPORTED failed] {r["content"]}' for r in records)
        ep = self.f.store.episode('ep_one')
        ep.update(member_ids=[r['evidence_id'] for r in records], doc={'text': doc, 'title': 'Large episode'})
        with self.f.store.tx() as db:
            self.f.store.put_records(db, 'fixture', records)
        with patch.object(self.f.store, 'get_many', wraps=self.f.store.get_many) as get:
            item, refs = self.f.router._episode_item(ep, {}, {'aurora', 'migration'}, include_claims=False,
                scope=self.f.scope, at=1792800000, record_limit=16, max_record_bytes=1024 * 1024)
        self.assertLessEqual(len(get.call_args.args[0]), 16)
        self.assertIn(records[-1]['evidence_id'], [r['evidence_id'] for r in refs])
        self.assertTrue(item['partial_episode'])
        self.assertEqual(item['omitted_observations'], 14)

    def test_oversized_record_is_omitted_before_json_decode(self):
        self.f.add_episode('ep_big', text='Aurora migration ' + 'x' * (1024 * 1024))
        ep = self.f.store.episode('ep_big')
        item, refs = self.f.router._episode_item(ep, {}, {'aurora', 'migration'}, include_claims=False,
            scope=self.f.scope, at=1792800000, record_limit=16, max_record_bytes=10_000)
        self.assertEqual(len(refs), 0)
        self.assertEqual(item['lines'], [])
        self.assertEqual(item['omitted_observations'], 1)


if __name__ == '__main__':
    unittest.main()
