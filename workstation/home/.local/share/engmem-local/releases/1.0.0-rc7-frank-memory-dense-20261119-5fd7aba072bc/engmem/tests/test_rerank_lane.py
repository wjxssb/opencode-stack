"""The vector lane brings candidates by meaning, the cross-encoder decides what stays and says when it is not sure. Models are stand-ins here."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from engmem.l1_client import ModelClient, ModelsUnavailable
from engmem.tests import test_retrieval_production as fixtures


class Models:
    def __init__(self, hits=(), scores=None, down=False):
        self.hits, self.score_of, self.down, self.asked = hits, scores or {}, down, []

    def search(self, query, scope, *, limit=50, timeout=30.0):
        return {"hits": list(self.hits)}

    def rerank(self, query, texts, *, timeout=30.0):
        if self.down:
            raise ModelsUnavailable("OSError")
        self.asked.append(list(texts))
        return [next((score for word, score in self.score_of.items() if word in text), -9.0) for text in texts]


class Lane(unittest.TestCase):
    setUp = fixtures.Retrieval.setUp
    tearDown = fixtures.Retrieval.tearDown
    add_episode = fixtures.Retrieval.add_episode
    single_episode = fixtures.Retrieval.single_episode
    frame = fixtures.Retrieval.frame

    def run_with(self, models, query='how did we restore the broken database yesterday', **kw):
        self.router.r.update(rerank_low=-2.0, rerank_high=2.0)
        with patch.object(self.router, '_models', return_value=models):
            return self.frame(query, budget=8000, **kw)

    def test_meaning_finds_what_shares_no_word(self):
        self.single_episode('ep_meaning', 'rolled the postgres cluster back from the nightly snapshot', .0)
        self.hs.facts.clear()
        frame = self.run_with(Models([('ep_meaning', 'x' * 12, .8)], {'postgres': 5.0}))
        self.assertEqual([item['episode_id'] for item in frame['relevant_history']], ['ep_meaning'])
        self.assertEqual(frame['source_match'], 'likely')

    def test_what_the_cross_encoder_rejects_does_not_come_back(self):
        self.single_episode('ep_noise', 'an unrelated note about the weather report', .0)
        self.hs.facts.clear()
        frame = self.run_with(Models([('ep_noise', 'x' * 12, .9)], {'weather': -5.0}))
        self.assertEqual(frame['relevant_history'], [])
        self.assertEqual(frame['status'], 'empty')

    def test_a_near_match_is_marked_and_the_frame_says_so(self):
        self.single_episode('ep_near', 'something about a database somewhere', .0)
        self.hs.facts.clear()
        frame = self.run_with(Models([('ep_near', 'x' * 12, .9)], {'database': 0.0}))
        self.assertTrue(frame['relevant_history'][0]['unsure'])
        self.assertEqual(frame['source_match'], 'unsure')

    def test_order_follows_the_cross_encoder(self):
        self.single_episode('ep_a', 'first candidate database alpha', .0)
        self.single_episode('ep_b', 'second candidate database beta', .0)
        self.hs.facts.clear()
        frame = self.run_with(Models([('ep_a', 'x' * 12, .9), ('ep_b', 'y' * 12, .5)], {'alpha': 3.0, 'beta': 8.0}))
        self.assertEqual([item['episode_id'] for item in frame['relevant_history']], ['ep_b', 'ep_a'])

    def test_an_exact_hit_stays_whatever_it_scores(self):
        self.single_episode('ep_exact', 'the failure was ERR_ZX81_STUCK in the importer', .0)
        self.hs.facts.clear()
        from engmem.l1 import Writer
        Writer(self.store, self.store.path.parent / 'l1.db').catch_up()
        self.router.__dict__.pop('_l1_reader', None)
        frame = self.run_with(Models([('ep_exact', 'x' * 12, .1)], {'ERR_ZX81': 5.0}), query='what was ERR_ZX81_STUCK about')
        self.assertTrue(any(item.get('exact') == 'ERR_ZX81_STUCK' for item in frame['relevant_history']))
        self.assertEqual(frame['source_match'], 'term_found')
        # Rejected as an answer: the line is still there, and nothing calls it one.
        frame = self.run_with(Models([('ep_exact', 'x' * 12, .1)], {'ERR_ZX81': -9.0}), query='what was ERR_ZX81_STUCK about')
        self.assertTrue(any(item.get('exact') == 'ERR_ZX81_STUCK' for item in frame['relevant_history']))
        self.assertEqual(frame['source_match'], 'unsure')

    def _word_everywhere(self, count=8):
        from engmem.l1 import Writer
        for n in range(count):
            self.add_episode(name=f'ep_w{n}', text=f'routine note {n} that mentions Vendor42X and nothing more')
        self.add_episode(name='ep_answer', text='we chose the Sennheiser pair after comparing repair options')
        self.hs.facts.clear()
        Writer(self.store, self.store.path.parent / 'l1.db').catch_up()
        self.router.__dict__.pop('_l1_reader', None)

    def test_a_word_the_question_uses_does_not_take_the_place_of_what_answers(self):
        self._word_everywhere()
        frame = self.run_with(Models([('ep_answer', 'x' * 12, .9)], {'Aurora': 6.0}), query='which headphones went with the Vendor42X amp')
        self.assertEqual(frame['relevant_history'][0]['episode_id'], 'ep_answer')
        self.assertEqual(frame['source_match'], 'likely')
        entry = frame['exact'][0]
        self.assertEqual(entry['term'], 'Vendor42X')
        self.assertEqual(entry['total'], 8)
        placed = [item for item in frame['relevant_history'] if item.get('exact')]
        self.assertEqual(entry['shown'], len(placed))
        if entry['shown'] < 8:
            self.assertIn('next_page', entry)

    def test_a_word_the_question_uses_is_not_called_exact(self):
        self._word_everywhere()
        frame = self.run_with(Models([], {}), query='which headphones went with the Vendor42X amp')
        self.assertTrue(any(item.get('exact') for item in frame['relevant_history']))
        self.assertEqual(frame['source_match'], 'unsure')

    def test_the_word_alone_is_a_lookup(self):
        self._word_everywhere()
        frame = self.run_with(Models([], {}), query='Vendor42X')
        self.assertEqual(frame['source_match'], 'term_found')
        self.assertTrue(frame['relevant_history'][0].get('exact'))

    def test_a_term_that_points_at_something_stays_first(self):
        self.add_episode(name='ep_one', text='the run tagged QX-77-ALPHA finished')
        self.add_episode(name='ep_other', text='another thing the question is near')
        self.hs.facts.clear()
        from engmem.l1 import Writer
        Writer(self.store, self.store.path.parent / 'l1.db').catch_up()
        self.router.__dict__.pop('_l1_reader', None)
        frame = self.run_with(Models([('ep_other', 'x' * 12, .9)], {'another': 9.0, 'QX-77': 6.0}), query='which build carried the tag QX-77-ALPHA in the end')
        self.assertEqual(frame['relevant_history'][0].get('exact'), 'QX-77-ALPHA')
        self.assertEqual(frame['source_match'], 'term_found')

    def test_a_part_of_a_near_match_stays_marked(self):
        long = ' '.join(f'database fragment number {n} of a long record' for n in range(60))
        self.single_episode('ep_near', long, .0)
        self.hs.facts.clear()
        self.router.r.update(rerank_low=-2.0, rerank_high=2.0)
        with patch.object(self.router, '_models', return_value=Models([('ep_near', 'x' * 12, .9)], {'database': 0.0})):
            frame = self.frame('how did we restore the broken database yesterday', budget=300)
        for item in frame['relevant_history']:
            self.assertTrue(item['unsure'])
        if frame['relevant_history']:
            self.assertEqual(frame['source_match'], 'unsure')

    def test_a_rerank_reader_gets_what_happened(self):
        from engmem.retrieval import _reader_text
        text = 'shell: ' + 'x' * 400 + ' -> the result that matters [tool observation] {"assessment":"CALL_COMPLETED"}'
        read = _reader_text(text)
        self.assertIn('the result that matters', read)
        self.assertNotIn('assessment', read)
        self.assertLess(len(read), 220)
        self.assertEqual(_reader_text('User: just what was said'), 'User: just what was said')

    def test_with_the_models_down_the_recall_still_answers_and_says_so(self):
        self.add_episode(name='ep_lex', text='Aurora migration failed with error 75; use staged rollback.')
        frame = self.run_with(Models(down=True), query='why did Aurora migration fail')
        self.assertTrue(frame['relevant_history'])
        self.assertTrue(any(w.startswith('rerank_unavailable') for w in frame['warnings']))
        self.assertEqual(frame['status'], 'partial')

    def test_a_reranker_that_failed_leaves_what_the_lane_found_as_leads(self):
        self.single_episode('ep_meaning', 'rolled the postgres cluster back from the nightly snapshot', .0)
        self.hs.facts.clear()
        frame = self.run_with(Models([('ep_meaning', 'x' * 12, .8)], down=True))
        self.assertEqual([item['episode_id'] for item in frame['relevant_history']], ['ep_meaning'])
        self.assertTrue(frame['relevant_history'][0]['unsure'])
        self.assertEqual(frame['source_match'], 'unsure')
        self.assertTrue(any(w.startswith('rerank_unavailable') for w in frame['warnings']))

        self.assertIsNone(self.router._models())

    def test_a_failed_reranker_with_no_word_index_still_answers(self):
        self.add_episode(name='ep_word', text='restore the broken database yesterday from the nightly snapshot')
        self.single_episode('ep_meaning', 'rolled the postgres cluster back', .0)
        self.router.__dict__['_lexical_index'] = SimpleNamespace(ready=False)
        frame = self.run_with(Models([('ep_meaning', 'x' * 12, .8)], down=True))
        self.assertEqual(frame['status'], 'partial')
        found = [item['episode_id'] for item in frame['relevant_history']]
        self.assertIn('ep_word', found)
        if 'ep_meaning' in found:
            self.assertLess(found.index('ep_word'), found.index('ep_meaning'))

    def test_configured_and_not_running_the_frame_says_so(self):
        self.add_episode(name='ep_lex', text='Aurora migration failed with error 75; use staged rollback.')
        self.router.r.update(rerank_low=-2.0, rerank_high=2.0)
        frame = self.frame('why did Aurora migration fail', budget=8000)
        self.assertTrue(frame['relevant_history'])
        self.assertIn('vector_unavailable:no_service', frame['warnings'])
        self.assertEqual(frame['status'], 'partial')
        self.assertNotIn('source_match', frame)

    def test_a_service_killed_during_the_recall_is_said_and_the_recall_answers(self):
        """A real socket that takes the question and dies: what a kill mid-recall looks like from here."""
        import os, socket, tempfile, threading
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            path = os.path.join(directory, 's.sock')
            server = socket.socket(socket.AF_UNIX)
            server.bind(path)
            server.listen(8)
            server.settimeout(10)
            def dies():
                try:
                    while True:
                        conn, _ = server.accept()
                        conn.recv(4096)
                        conn.close()
                except OSError:
                    pass
            threading.Thread(target=dies, daemon=True).start()
            self.add_episode(name='ep_lex', text='Aurora migration failed with error 75; use staged rollback.')
            self.router.r.update(rerank_low=-2.0, rerank_high=2.0, models_socket=path)
            frame = self.frame('why did Aurora migration fail', budget=8000)
            server.close()
        self.assertTrue(frame['relevant_history'])
        self.assertTrue(any(w.startswith('vector_unavailable') for w in frame['warnings']), frame['warnings'])
        self.assertTrue(any(w.startswith('rerank_unavailable') for w in frame['warnings']), frame['warnings'])
        self.assertEqual(frame['status'], 'partial')
        self.assertNotIn('source_match', frame)

    def _with_claim(self, name='ep_turn', claim='We settled on the third option, the amber relay, because it held under load.'):
        self.single_episode(name, 'which option should we use for the relay', .0)
        self.hs.facts.clear()
        record = fixtures.normalize({'event_type': 'assistant_message', 'source_record_id': name + '_said', 'canonical_session_id': name + '_session',
                                     'event_time': '2026-01-03T00:00:30+00:00', 'recorded_at': '2026-01-03T00:01:00+00:00', 'content': claim}, self.ctx)
        self.assertEqual(record['evidence_class'], 'MODEL_CLAIM')
        ep = self.store.episode(name)
        doc = {**ep['doc'], 'claims': {'text': claim, 'member_ids': [record['evidence_id']]}}
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', [record])
            self.store.upsert_episode(db, {**ep, 'revision': ep['revision'] + '-claim', 'doc': doc})
        return record

    SCORES = {'amber': 6.0, 'option': 5.0}

    def test_the_answer_in_the_assistant_s_text_reaches_the_frame_under_its_own_source_and_label(self):
        from engmem.retrieval import short
        record = self._with_claim()
        frame = self.run_with(Models([('ep_turn', 'x' * 12, .9)], self.SCORES))
        lines = frame['relevant_history'][0]['lines']
        claim = [line for line in lines if line['id'] == short(record['evidence_id'])]
        self.assertEqual(len(claim), 1)
        self.assertEqual(claim[0]['authority'], 'CLAIM_ONLY')
        self.assertIn('amber relay', claim[0]['text'])
        self.assertIn(record['evidence_id'], frame['relevant_history'][0]['source_ids'])
        source = next(source for source in frame['sources'] if source['id'] == record['evidence_id'])
        self.assertFalse(source['independent'])

    def test_a_passage_is_the_record_s_own_words(self):
        from engmem.retrieval import short
        long = ' '.join(f'plain filler sentence number {n} about nothing in particular.' for n in range(60)) + ' The amber relay held under load. ' + ' '.join(f'more filler {n}.' for n in range(40))
        record = self._with_claim(claim=long)
        frame = self.run_with(Models([('ep_turn', 'x' * 12, .9)], self.SCORES))
        claim = next(line for line in frame['relevant_history'][0]['lines'] if line['id'] == short(record['evidence_id']))
        self.assertIn('amber relay', claim['text'])
        self.assertIn(claim['text'].lstrip('…'), ' '.join(long.split()))

    def test_a_deleted_claim_is_never_read(self):
        record = self._with_claim()
        with self.store.tx() as db:
            self.store.add_tombstone(db, record['evidence_id'], None, 'owner_message_deleted')
        models = Models([('ep_turn', 'x' * 12, .9)], self.SCORES)
        frame = self.run_with(models)
        self.assertNotIn('amber relay', json.dumps(frame, ensure_ascii=False))
        self.assertNotIn('amber relay', json.dumps(models.asked, ensure_ascii=False))

    def test_a_deleted_session_is_never_read(self):
        self._with_claim()
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:ep_turn_session', None, 'owner_session_deleted')
        models = Models([('ep_turn', 'x' * 12, .9)], self.SCORES)
        frame = self.run_with(models)
        self.assertNotIn('amber relay', json.dumps(frame, ensure_ascii=False))
        self.assertNotIn('amber relay', json.dumps(models.asked, ensure_ascii=False))

    def test_nothing_read_as_answering_leaves_it_out(self):
        self._with_claim()
        frame = self.run_with(Models([('ep_turn', 'x' * 12, .9)], {'amber': -9.0, 'option': 5.0}))
        self.assertNotIn('amber relay', json.dumps([item['lines'] for item in frame['relevant_history']], ensure_ascii=False))

    def test_only_the_first_episodes_are_read_again(self):
        from engmem import retrieval
        for n in range(retrieval.PASSAGE_EPISODES + 2):
            self._with_claim(name=f'ep_{n}', claim=f'distinct passage marker {n} amber')
        models = Models([(f'ep_{n}', 'x' * 12, .9 - n / 10) for n in range(retrieval.PASSAGE_EPISODES + 2)], {'option': 5.0})
        self.run_with(models)
        self.assertEqual(len(models.asked), 1 + retrieval.PASSAGE_EPISODES)

    def test_a_passage_read_that_fails_keeps_the_frame_and_says_so(self):
        self._with_claim()
        class Once(Models):
            def rerank(self, query, texts, *, timeout=30.0):
                if self.asked:
                    raise ModelsUnavailable('TimeoutError')
                return super().rerank(query, texts, timeout=timeout)
        frame = self.run_with(Once([('ep_turn', 'x' * 12, .9)], {'option': 5.0}))
        self.assertTrue(frame['relevant_history'])
        self.assertIn('passages_not_read:TimeoutError', frame['warnings'])

    def _with_tool_line(self, name='ep_tool', tool_name='shell', content='The amber relay held under load.', **fields):
        self.single_episode(name, 'which option should we use for the relay', .0)
        self.hs.facts.clear()
        record = fixtures.normalize({'event_type': 'tool_result', 'source_record_id': name + '_tool', 'canonical_session_id': name + '_session', 'tool_name': tool_name,
                                     'completion_state': 'succeeded', 'event_time': '2026-01-03T00:00:30+00:00', 'recorded_at': '2026-01-03T00:01:00+00:00', 'content': content}, self.ctx)
        record.update(fields)
        ep = self.store.episode(name)
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', [record])
            self.store.upsert_episode(db, {**ep, 'revision': ep['revision'] + '-tool', 'member_ids': [*ep['member_ids'], record['evidence_id']]})
        return record

    def test_a_history_read_is_not_read_as_answering(self):
        from engmem.observations import HISTORY_READERS
        models = Models([('ep_tool', 'x' * 12, .9)], self.SCORES)
        self._with_tool_line(tool_name=sorted(HISTORY_READERS)[0])
        self.run_with(models)
        self.assertNotIn('amber relay', json.dumps(models.asked[1:], ensure_ascii=False))

    def test_a_passage_keeps_what_the_tool_s_report_said_of_it(self):
        from engmem.retrieval import short
        report = {'reported_status': 'completed', 'assessment': 'NOT_PROVEN', 'reason': 'said so itself'}
        record = self._with_tool_line(tool_observation=report)
        frame = self.run_with(Models([('ep_tool', 'x' * 12, .9)], self.SCORES))
        line = next(line for line in frame['relevant_history'][0]['lines'] if line['id'] == short(record['evidence_id']))
        self.assertIn('amber relay', line['text'])
        self.assertIn('task_success=NOT_PROVEN', line['text'])
        self.assertEqual(line['tool_observation'], report)

    def test_a_passage_keeps_a_record_s_media_out_of_its_words(self):
        from engmem.retrieval import _passage_text
        record = {'evidence_class': 'TOOL_RESULT', 'content': 'The amber relay held. [attached image/png "shot.png" (/tmp/shot.png); bytes not stored in memory] And stayed.'}
        self.assertNotIn('/tmp/shot.png', _passage_text(record))
        self.assertIn('amber relay', _passage_text(record))

    def test_a_small_budget_still_carries_what_was_read_as_answering(self):
        from engmem.retrieval import short
        record = self._with_claim()
        self.router.r.update(rerank_low=-2.0, rerank_high=2.0)
        with patch.object(self.router, '_models', return_value=Models([('ep_turn', 'x' * 12, .9)], self.SCORES)):
            frame = self.frame('how did we restore the broken database yesterday', budget=400)
        ids = [line['id'] for item in frame['relevant_history'] for line in item['lines']]
        self.assertIn(short(record['evidence_id']), ids)
        self.assertLessEqual(frame['budget']['used_tokens'], 400)

    def test_an_index_still_building_is_said(self):
        self.add_episode(name='ep_lex', text='Aurora migration failed with error 75; use staged rollback.')
        class Building(Models):
            def search(self, query, scope, *, limit=50, timeout=30.0):
                return {"hits": [], "ready": False}
        frame = self.run_with(Building(), query='why did Aurora migration fail')
        self.assertIn('vector_index_building', frame['warnings'])


class Client(unittest.TestCase):
    def test_no_socket_is_unavailable_not_an_error(self):
        with self.assertRaises(ModelsUnavailable):
            ModelClient('/nonexistent/socket').status()


if __name__ == '__main__':
    unittest.main()
