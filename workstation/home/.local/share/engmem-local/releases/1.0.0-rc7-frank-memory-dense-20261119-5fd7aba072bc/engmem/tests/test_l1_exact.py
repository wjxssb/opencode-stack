"""Exact lookups are complete by construction: whatever a record says is found, shown verbatim, counted when it does not fit, gone
when its source is gone, and a session not searched is said to be not searched."""
import json
import re
import unittest

from engmem.canonical import normalize
from engmem.l1 import exact_terms, indexable, record_text, Reader, Writer
from engmem.retrieval import _SOURCE_REF
from engmem.store import digest, scope_key
from engmem.tests import test_retrieval_production as fixtures


class Terms(unittest.TestCase):
    def test_what_a_question_names_exactly(self):
        for question, wanted in (
            ('why did ECONNRESET happen at src/server/main.py', ['src/server/main.py', 'ECONNRESET']),
            ('之前 qwen-27b 怎么配的', ['qwen-27b']),
            ('媒体 media:abc123def456 在哪', ['media:abc123def456']),
            ('what is "the exact phrase" about', ['the exact phrase']),
            ('`foo bar` and 「错误 信息 码」', None),
            ('tell me about the deployment', []),
            ('getMemoryStatus returned what', ['getMemoryStatus']),
            ('QUAL-AB12CD34EF56', ['QUAL-AB12CD34EF56']),
        ):
            found = exact_terms(question)
            if wanted is None:
                self.assertEqual(set(found), {'foo bar', '错误 信息 码'})
            else:
                self.assertEqual(found, wanted, question)

    def test_a_path_keeps_its_root_and_a_sentence_keeps_its_brackets(self):
        self.assertEqual(exact_terms('see /home/frank/a.txt)'), ['/home/frank/a.txt'])
        self.assertEqual(exact_terms('(a/b_c)'), ['a/b_c'])
        self.assertEqual(exact_terms('call foo_bar(baz) now'), ['foo_bar(baz)'])
        self.assertEqual(exact_terms('at https://example.com/a?b=c&d=1.'), ['https://example.com/a?b=c&d=1'])

    def test_a_long_query_is_bounded(self):
        self.assertLessEqual(len(exact_terms(' '.join(f'name_{n}' for n in range(50)))), 6)


class Lookup(unittest.TestCase):
    setUp = fixtures.Retrieval.setUp
    tearDown = fixtures.Retrieval.tearDown
    add_episode = fixtures.Retrieval.add_episode
    single_episode = fixtures.Retrieval.single_episode
    frame = fixtures.Retrieval.frame

    def index(self):
        self.writer = getattr(self, 'writer', None) or Writer(self.store, self.store.path.parent / 'l1.db')
        self.writer.catch_up()
        self.router.__dict__.pop('_l1_reader', None)
        self.router.__dict__.pop('_coverage_cache', None)

    def record_with(self, name, text, **extra):
        self.single_episode(name, text, .0, **extra) if extra else self.single_episode(name, text, .0)
        self.index()

    def lines(self, frame):
        return [line for item in frame['relevant_history'] if item.get('exact') for line in item['lines']]

    def test_a_token_is_found_however_little_else_matches(self):
        self.record_with('ep_a', 'nothing else in this record matters TOKEN_ZX81Q9 at all')
        frame = self.frame('is TOKEN_ZX81Q9 anywhere', budget=8000)
        self.assertEqual(frame['exact'][0]['total'], 1)
        self.assertEqual(frame['exact'][0]['shown'], 1)
        self.assertIn('TOKEN_ZX81Q9', self.lines(frame)[0]['text'])

    def test_case_does_not_matter(self):
        self.record_with('ep_a', 'error ECONNRESET on read')
        self.assertEqual(self.frame('`econnreset`', budget=8000)['exact'][0]['total'], 1)

    def test_a_token_past_every_excerpt_limit_is_found(self):
        self.record_with('ep_a', 'x ' * 30000 + 'FAR_TOKEN_77 tail')
        frame = self.frame('FAR_TOKEN_77', budget=8000)
        self.assertEqual(frame['exact'][0]['total'], 1)
        self.assertIn('FAR_TOKEN_77', self.lines(frame)[0]['text'])

    def test_each_line_is_verbatim_from_its_record(self):
        self.record_with('ep_a', 'first   part\n\nof the VERBATIM_TOKEN_1 record, as it was written')
        frame = self.frame('VERBATIM_TOKEN_1', budget=8000)
        line = self.lines(frame)[0]
        record = self.store.get(line['id'] if line['id'].startswith('ev_') else 'ev_' + line['id']) if line['id'].startswith('ev_') else None
        records = self.store.q("SELECT evidence_id FROM evidence WHERE evidence_id LIKE ?", ('ev_' + line['id'] + '%',))
        record = record or self.store.get(records[0][0])
        self.assertIn(line['text'].strip('…'), record_text(record))

    def test_a_deleted_source_is_gone_from_the_index_and_the_frame(self):
        self.record_with('ep_a', 'held by DELETE_ME_TOKEN only')
        self.assertEqual(self.frame('DELETE_ME_TOKEN', budget=8000)['exact'][0]['total'], 1)
        evidence = self.store.q("SELECT evidence_id FROM evidence")
        target = next(row[0] for row in evidence if 'DELETE_ME_TOKEN' in json.dumps(self.store.get(row[0])))
        with self.store.tx() as db:
            self.store.add_tombstone(db, target, None, 'owner_message_deleted')
        # At render time, before the index has heard of it.
        frame = self.frame('DELETE_ME_TOKEN', budget=8000)
        self.assertEqual(self.lines(frame), [])
        self.index()
        frame = self.frame('DELETE_ME_TOKEN', budget=8000)
        self.assertEqual(frame['exact'][0]['total'], 0)
        self.assertNotIn('DELETE_ME_TOKEN', json.dumps(frame['relevant_history']))
        reader = Reader(self.store.path.parent / 'l1.db', self.store)
        self.assertEqual(reader.counts(scope_key(self.scope), 'DELETE_ME_TOKEN'), {})

    def test_a_deleted_session_is_gone_too(self):
        self.record_with('ep_a', 'held by SESSION_GONE_TOKEN only')
        session = self.frame('SESSION_GONE_TOKEN', budget=8000)['relevant_history'][0]['session']
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:' + session, None, 'owner_session_deleted')
        self.assertEqual(self.lines(self.frame('SESSION_GONE_TOKEN', budget=8000)), [])
        self.index()
        reader = Reader(self.store.path.parent / 'l1.db', self.store)
        self.assertEqual(reader.counts(scope_key(self.scope), 'SESSION_GONE_TOKEN'), {})

    def test_a_newer_revision_takes_the_old_record_out_and_the_mark_passes_other_lineage(self):
        self.record_with('ep_a', 'held by REVISED_TOKEN_1 only')
        reader = Reader(self.store.path.parent / 'l1.db', self.store)
        self.assertTrue(reader.counts(scope_key(self.scope), 'REVISED_TOKEN_1'))
        old = next(row[0] for row in self.store.q("SELECT evidence_id FROM evidence") if 'REVISED_TOKEN_1' in json.dumps(self.store.get(row[0])))
        with self.store.tx() as db:
            self.store.add_lineage(db, 'ev_' + 'b' * 64, old, 'supersedes')
            for n in range(300):
                self.store.add_lineage(db, f'ev_child_{n}', 'ev_' + 'c' * 64, 'derived_from')
        self.index()
        self.assertEqual(reader.counts(scope_key(self.scope), 'REVISED_TOKEN_1'), {})
        # Past every row of other kinds after the last supersession: an idle poll reads none of them again.
        self.assertEqual(self.writer._mark('lineage'), self.store.q("SELECT max(rowid) FROM lineage")[0][0])

    def test_more_than_fit_are_counted_and_paged(self):
        for n in range(30):
            self.single_episode(f'ep_{n}', f'many hold PAGED_TOKEN_9 number {n}', .0)
        self.index()
        seen, page, calls = set(), 0, 0
        while True:
            frame = self.frame('PAGED_TOKEN_9', budget=1200, page=page)
            entry = frame['exact'][0]
            self.assertEqual(entry['total'], 30)
            seen |= {line['id'] for line in self.lines(frame)}
            self.assertEqual(entry['shown'], len(self.lines(frame)))
            self.assertGreater(entry['shown'], 0)
            calls += 1
            if 'next_page' not in entry:
                break
            page = entry['next_page']
            self.assertLess(calls, 40)
        self.assertEqual(len(seen), 30)

    def test_coverage_says_what_was_not_searched(self):
        self.record_with('ep_a', 'something')
        session = 'ep_a_session'
        with self.store.tx() as db:
            self.store.set_admission(db, session, self.scope.as_dict(), 'rev', 2, 'CURRENT', 'admitted', {})
        frame = self.frame('nothing matches this at all whatsoever', budget=8000)
        self.assertEqual(frame['coverage']['sessions'], 1)
        with self.store.tx() as db:
            db.execute("UPDATE admission SET state='LAGGING' WHERE session_id=?", (session,))
        self.router.__dict__.pop('_coverage_cache', None)
        frame = self.frame('nothing matches this at all whatsoever', budget=8000)
        self.assertEqual(frame['coverage'], {'sessions': 0, 'not_searched': {'LAGGING': 1}})

    def test_without_an_index_it_says_so(self):
        self.single_episode('ep_a', 'NOT_INDEXED_TOKEN here', .0)
        frame = self.frame('NOT_INDEXED_TOKEN', budget=8000)
        self.assertEqual(frame['exact'], [{'term': 'NOT_INDEXED_TOKEN', 'not_searched': 'index_not_ready'}])
        self.assertEqual(frame['coverage'].get('index'), 'not_ready')

    def test_what_the_index_has_not_reached_is_counted(self):
        self.record_with('ep_a', 'something')
        self.single_episode('ep_b', 'something later', .0)
        self.router.__dict__.pop('_coverage_cache', None)
        self.assertGreater(self.frame('nothing matches this', budget=8000)['coverage']['index_behind_records'], 0)

    def test_a_line_written_with_memory_in_front_of_it_is_found_and_says_so(self):
        record = normalize({'event_type': 'assistant_message', 'source_record_id': 'said', 'canonical_session_id': 'ses_said',
                            'event_time': '2026-01-03T00:00:00+00:00', 'recorded_at': '2026-01-03T00:01:00+00:00', 'content': 'we chose DERIVED_TOKEN_5',
                            'memory_origin': True, 'synthetic': True, 'derived_from': ['ev_' + 'a' * 64]}, self.ctx)
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', [record])
        self.index()
        frame = self.frame('DERIVED_TOKEN_5', budget=8000)
        self.assertEqual(frame['exact'][0]['total'], 1)
        line = self.lines(frame)[0]
        self.assertTrue(line['memory_derived'])
        self.assertEqual(line['authority'], record['authority_level'])

    def test_an_index_of_another_version_starts_over(self):
        self.record_with('ep_a', 'held VERSIONED_TOKEN_1 here')
        reader = Reader(self.store.path.parent / 'l1.db', self.store)
        self.assertTrue(reader.counts(scope_key(self.scope), 'VERSIONED_TOKEN_1'))
        with self.writer.db:
            self.writer._set('version', 1)
            self.writer.db.execute("DELETE FROM records")
        rebuilt = Writer(self.store, self.store.path.parent / 'l1.db')
        rebuilt.catch_up()
        self.assertTrue(reader.counts(scope_key(self.scope), 'VERSIONED_TOKEN_1'))
        self.assertEqual(rebuilt._mark('version'), 2)

    def test_what_memory_returned_is_not_indexed(self):
        record = {'evidence_class': 'MEMORY_RECALL', 'content': 'RECALLED_TOKEN'}
        self.assertFalse(indexable(record))
        self.assertFalse(indexable({'evidence_class': 'TOOL_RESULT', 'privacy': {'excluded': True}}))
        self.assertFalse(indexable({'evidence_class': 'TOOL_RESULT', 'fork_copy_of': 'x'}))
        self.assertTrue(indexable({'evidence_class': 'MODEL_CLAIM', 'memory_origin': True}))

    def test_metrics_name_the_intents_and_never_the_term(self):
        # 2026-11-10 audit: the exact-lookup loop reused `found`, so metrics["intents"] held the last lookup, its term with it, and the
        # bridge wrote that query text to its journal 305 times in 45 h.
        self.record_with('ep_a', 'the deploy broke on JOURNAL_TERM_7Q again')
        for mode in ('auto', 'manual'):
            frame, metrics = self.router.frame(self.scope, 'why did JOURNAL_TERM_7Q fail', mode=mode, budget=8000,
                                               binding={'directory': str(self.path), 'session_id': 'ses1'})
            self.assertEqual(frame['exact'][0]['term'], 'JOURNAL_TERM_7Q', mode)
            self.assertEqual(metrics['intents'], ['episodic'], mode)
            self.assertEqual(metrics['intents'], frame['intents'], mode)
            self.assertNotIn('JOURNAL_TERM_7Q', json.dumps(metrics, default=str), mode)

    def test_a_single_identifier_query_gets_a_frame(self):
        self.record_with('ep_a', 'held LONELY_TOKEN_2 here')
        frame = self.frame('LONELY_TOKEN_2', mode='auto') if False else self.frame('LONELY_TOKEN_2', budget=None)
        self.assertEqual(frame['exact'][0]['total'], 1)


if __name__ == '__main__':
    unittest.main()
