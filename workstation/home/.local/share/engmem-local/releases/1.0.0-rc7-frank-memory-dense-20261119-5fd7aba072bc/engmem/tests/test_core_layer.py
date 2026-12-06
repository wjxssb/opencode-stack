"""L3: only a person's own words, byte-stable until an entry changes, newest on a topic stands, and a deleted source is gone at once."""
import dataclasses
import json
import unittest

from engmem import core_layer
from engmem.canonical import normalize
from engmem.store import scope_key as store_scope_key
from engmem.tests import test_retrieval_production as fixtures


class Core(unittest.TestCase):
    setUp = fixtures.Retrieval.setUp
    tearDown = fixtures.Retrieval.tearDown
    add_episode = fixtures.Retrieval.add_episode

    def said(self, name, text, at='2026-02-01T00:00:00+00:00'):
        record = normalize({'event_type': 'user_message', 'source_record_id': name, 'canonical_session_id': 'ses_' + name, 'event_time': at,
                            'recorded_at': at, 'content': text}, self.ctx)
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', [record])
        return record

    def build(self, picks=None, **kw):
        picks = picks or (lambda statements: [{'n': n, 'topic': 'style'} for n in range(len(statements))])
        def ask(system, user):
            self.calls.append(user)
            statements = user.split('STATEMENTS:\n')[1].splitlines()
            return json.dumps(picks(statements))
        self.__dict__.setdefault('calls', [])
        return core_layer.build(self.cfg, self.store, self.scope, ask, **kw)

    def text(self):
        return self.router.core_text(self.scope)

    def test_only_a_person_s_own_lasting_statements_are_considered(self):
        kept = self.said('a', 'Always answer me in Chinese please')
        self.said('b', 'run the tests now')
        rows = core_layer.candidates(self.store, self.scope)
        self.assertEqual([row[0] for row in rows], [kept['evidence_id']])

    def test_a_line_is_the_statement_itself_with_its_source(self):
        record = self.said('a', 'Always   answer me in Chinese please')
        self.build()
        self.assertIn(f"[{record['evidence_id'][3:15]}] style: Always answer me in Chinese please", self.text())

    def test_a_model_writes_nothing_that_is_shown(self):
        self.said('a', 'Always answer me in Chinese please')
        self.build(lambda s: [{'n': 0, 'topic': 'style', 'text': 'INVENTED BY THE MODEL'}])
        self.assertNotIn('INVENTED', self.text())

    def test_bytes_do_not_change_until_an_entry_does(self):
        self.said('a', 'Always answer me in Chinese please')
        self.said('b', 'Never push to main without asking', at='2026-02-02T00:00:00+00:00')
        self.build(lambda s: [{'n': n, 'topic': f'topic{n}'} for n in range(len(s))])
        first = self.text()
        before = core_layer._path(self.cfg, self.scope).read_bytes()
        self.build(lambda s: [])
        self.assertEqual(self.text(), first)
        self.assertEqual(core_layer._path(self.cfg, self.scope).read_bytes(), before)
        self.build(lambda s: [{'n': n, 'topic': f'topic{n}'} for n in range(len(s))], force=True)
        self.assertEqual(self.text(), first)

    def test_the_newer_statement_stands_and_the_older_stays_on_record(self):
        old = self.said('a', 'Always answer me in Chinese please')
        new = self.said('b', 'From now on always answer me in English', at='2026-03-01T00:00:00+00:00')
        self.build()
        self.assertIn('in English', self.text())
        self.assertNotIn('in Chinese', self.text())
        entry = core_layer.load(self.cfg, self.scope)['entries'][0]
        self.assertEqual(entry['source'], new['evidence_id'])
        self.assertEqual(entry['replaced'], [old['evidence_id']])

    def test_an_older_statement_found_later_does_not_replace_a_newer_one(self):
        new = self.said('b', 'From now on always answer me in English', at='2026-03-01T00:00:00+00:00')
        self.build()
        old = self.said('a', 'Always answer me in Chinese please', at='2026-02-01T00:00:00+00:00')
        self.build(force=True)
        entry = core_layer.load(self.cfg, self.scope)['entries'][0]
        self.assertEqual(entry['source'], new['evidence_id'])
        self.assertEqual(entry['replaced'], [old['evidence_id']])

    def test_a_deleted_source_is_gone_at_once_before_any_build(self):
        record = self.said('a', 'Always answer me in Chinese please')
        self.build()
        self.assertTrue(self.text())
        with self.store.tx() as db:
            self.store.add_tombstone(db, record['evidence_id'], None, 'owner_message_deleted')
        self.assertEqual(self.text(), '')

    def test_a_deleted_session_is_gone_too(self):
        self.said('a', 'Always answer me in Chinese please')
        self.build()
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:ses_a', None, 'owner_session_deleted')
        self.assertEqual(self.text(), '')

    def test_a_deleted_statement_leaves_the_file_at_the_next_build_and_is_not_asked_about(self):
        record = self.said('a', 'Always answer me in Chinese please')
        self.said('b', 'Never push to main without asking', at='2026-02-02T00:00:00+00:00')
        self.build(lambda s: [{'n': n, 'topic': f'topic{n}'} for n in range(len(s))])
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:ses_a', None, 'owner_session_deleted')
        self.calls.clear()
        self.build(lambda s: [{'n': n, 'topic': f'topic{n}'} for n in range(len(s))], force=True)
        written = core_layer._path(self.cfg, self.scope).read_text()
        self.assertNotIn('in Chinese', written);self.assertNotIn(record['evidence_id'], written)
        self.assertNotIn('in Chinese', '\n'.join(self.calls))
        self.assertIn('without asking', written)

    def test_when_the_newest_is_deleted_the_one_it_replaced_stands_again(self):
        old = self.said('a', 'Always answer me in Chinese please')
        self.said('b', 'From now on always answer me in English', at='2026-03-01T00:00:00+00:00')
        self.build()
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:ses_b', None, 'owner_session_deleted')
        self.build(lambda s: [])
        entry = core_layer.load(self.cfg, self.scope)['entries'][0]
        self.assertEqual((entry['source'], entry['replaced']), (old['evidence_id'], []))
        self.assertIn('in Chinese', self.text())
        self.assertNotIn('in English', core_layer._path(self.cfg, self.scope).read_text())

    def test_a_scope_no_longer_built_loses_what_was_deleted_and_its_file_when_empty(self):
        self.said('a', 'Always answer me in Chinese please')
        self.build()
        path = core_layer._path(self.cfg, self.scope)
        core_layer.settle_rest(self.cfg, self.store, {path.stem})
        self.assertTrue(path.exists())
        core_layer.settle_rest(self.cfg, self.store, set())
        self.assertTrue(path.exists())
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:ses_a', None, 'owner_session_deleted')
        core_layer.settle_rest(self.cfg, self.store, set())
        self.assertFalse(path.exists())

    def test_a_model_that_fails_on_one_scope_holds_back_only_that_scope(self):
        self.said('a', 'Always answer me in Chinese please')
        other = dataclasses.replace(self.scope, project_id='project_other', workspace_id='workspace_other', worktree_id='worktree_other')
        def ask(system, user):
            raise ValueError('CORE_ANSWER_UNREADABLE')
        counts, failed, built = core_layer.build_scopes(self.cfg, self.store, [self.scope, other], ask)
        self.assertEqual(list(failed.values()), ['CORE_ANSWER_UNREADABLE'])
        self.assertEqual(built, {store_scope_key(other)})
        self.assertEqual(counts, {store_scope_key(other)[:8]: 0})
        self.assertEqual(self.build(), 1)

    def test_the_route_answers_only_where_recall_would(self):
        from types import SimpleNamespace
        from engmem.bridge import Bridge
        from engmem.scope import Scope
        self.said('a', 'Always answer me in Chinese please')
        self.build()
        scope = self.scope.as_dict()
        admissions = {'ses_a': {'state': 'CURRENT', 'scope': scope, 'trust_epoch_id': 'e'}, 'ses_gap': {'state': 'GAP', 'scope': scope, 'trust_epoch_id': 'e'},
                      'ses_old': {'state': 'CURRENT', 'scope': scope, 'trust_epoch_id': 'other'}, 'ses_gone': {'state': 'CURRENT', 'scope': scope, 'trust_epoch_id': 'e'}}
        sessions = {'ses_a': {'directory': '/d'}, 'ses_gap': {'directory': '/d'}, 'ses_old': {'directory': '/d'}, 'ses_gone': {'directory': '/d', 'deleted_at': 1.0}}
        host = SimpleNamespace(cfg={'retrieval': {'auto_recall_directories': ['/d', '/moved']}}, epoch={'epoch_id': 'e'},
                               store=SimpleNamespace(admission=admissions.get, session=sessions.get), router=SimpleNamespace(core_text=lambda scope: 'CORE'))
        ask = lambda **body: Bridge.core(host, {'session_id': 'ses_a', 'directory': '/d', **body})['text']
        self.assertEqual(ask(), 'CORE')
        self.assertEqual(ask(acp_scope='subagent'), 'CORE')
        self.assertEqual(ask(acp_scope='unknown'), '')
        self.assertEqual(ask(directory='/elsewhere'), '')
        self.assertEqual(ask(directory='/moved'), '')
        self.assertEqual(ask(directory=None), '')
        for session in ('ses_gap', 'ses_old', 'ses_gone', None):
            self.assertEqual(ask(session_id=session), '')
        # Not captured yet, as every session is on its first request: the proof a full recall takes decides, and it is not asked when the fences above already refuse.
        proved = {'ses_new': self.scope}
        def prove(session, directory):
            if session == 'ses_down':
                raise OSError('owner')
            return proved.get(session) if directory == '/d' else None
        host._proved_scope = prove
        self.assertEqual(ask(session_id='ses_new'), 'CORE')
        self.assertEqual(ask(session_id='ses_new', directory='/moved'), '')
        self.assertEqual(ask(session_id='ses_refused'), '')
        self.assertIsNone(ask(session_id='ses_down'))
        self.assertEqual(ask(session_id='ses_new', directory='/elsewhere'), '')
        self.assertEqual(ask(session_id='ses_new', acp_scope='unknown'), '')
        self.assertEqual(ask(session_id='ses_gap'), '')

    def test_a_session_not_captured_yet_is_proved_as_recall_proves_it(self):
        from types import SimpleNamespace
        from engmem.bridge import Bridge
        calls = []
        def proof(session, directory, scope, snapshot=None):
            calls.append((session, directory, scope, snapshot))
            return {'allowed': session == 'ses_ok', 'state': {'ses_lag': 'LAGGING', 'ses_gap': 'GAP', 'ses_bad': 'QUARANTINED'}.get(session)}
        host = SimpleNamespace(session_directory=lambda session: '/d', _scope=lambda directory, session: 'S', _proof=proof)
        self.assertEqual(Bridge._proved_scope(host, 'ses_ok', '/d'), 'S')
        self.assertEqual(Bridge._proved_scope(host, 'ses_lag', '/d'), 'S')
        for session in ('ses_no', 'ses_gap', 'ses_bad'):
            self.assertIsNone(Bridge._proved_scope(host, session, '/d'))
        self.assertIsNone(Bridge._proved_scope(host, 'ses_ok', '/moved'))
        self.assertEqual(len(calls), 5)

    def test_it_holds_at_most_its_size_and_keeps_the_newest(self):
        entries = [{'topic': f't{n:03d}', 'source': f'ev_{n:064d}', 'text': 'x', 'time': f'2026-01-{n % 28 + 1:02d}', 'replaced': []} for n in range(60)]
        self.assertEqual(len(core_layer.merge(entries, [])), core_layer.MAX_ENTRIES)

    def test_an_unreadable_answer_is_a_failed_call_and_the_statements_stay_unseen(self):
        self.assertEqual(core_layer._picks('[{"n": 1, "topic": "a"}] thanks'), [{'n': 1, 'topic': 'a'}])
        self.assertEqual(core_layer._picks('[]'), [])
        for answer in ('sorry, no', '[not json]'):
            with self.assertRaises(ValueError):
                core_layer._picks(answer)
        self.said('s1', 'always use tabs in this repo')
        with self.assertRaises(ValueError):
            core_layer.build(self.cfg, self.store, self.scope, lambda system, user: 'sorry, no')
        self.assertEqual(core_layer.load(self.cfg, self.scope)['entries'], [])
        self.assertEqual(self.build(), 1)


if __name__ == '__main__':
    unittest.main()
