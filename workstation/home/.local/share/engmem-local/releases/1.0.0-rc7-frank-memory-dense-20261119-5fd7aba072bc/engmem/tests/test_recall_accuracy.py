"""The accuracy harness: ground truth from the store, nothing written, and replay gives what the engine gave."""
import json
import unittest

from engmem import recall_accuracy as A
from engmem.store import scope_key
from engmem.tests import test_retrieval_production as TRP


class Fixture:
    setUp_base, tearDown_base, add_episode = TRP.Retrieval.setUp, TRP.Retrieval.tearDown, TRP.Retrieval.add_episode

    def setUp(self):
        self.setUp_base()
        self.addCleanup(self.tearDown_base)
        self.cfg['state_dir'] = str(self.path)
        scope = json.dumps(self.scope.as_dict())
        self.docs = {}
        for name, text in (('ep_cn', '[aaaaaaaaaaaa USER_DECLARED 2026] User: 这个隔离示例服务在并发时偶发超时需要重试 and more\n'),
                           ('ep_id', '[bbbbbbbbbbbb TOOL_REPORTED failed] shell: run -> flaky_widget_loader raised ValueError at /srv/app/widgets/loader.py\n'),
                           ('ep_en', '[cccccccccccc USER_DECLARED 2026] User: please migrate the billing reconciliation pipeline onto staged rollback\n')):
            self.add_episode(name, text=text)
            self.docs[name] = text
        with self.store.tx() as db:
            db.execute("INSERT INTO admission SELECT session_id,?,'r',2,'CURRENT','x','{}',0,NULL FROM episodes", (scope,))
            db.execute('UPDATE episodes SET scope_key=?', (scope_key(self.scope),))
            for name, text in self.docs.items():
                row = db.execute('SELECT doc_json FROM episodes WHERE episode_id=?', (name,)).fetchone()
                doc = {**json.loads(row[0]), 'text': text}
                db.execute('UPDATE episodes SET doc_json=? WHERE episode_id=?', (json.dumps(doc), name))

    def build(self, **kw):
        return A.build(self.cfg, store=self.store, per_class=4, **kw)


class Set(Fixture, unittest.TestCase):
    def test_a_question_s_answer_is_every_episode_holding_its_text(self):
        questions = {q['class']: q for q in self.build()['questions']}
        self.assertEqual(questions['zh']['episodes'], ['ep_cn'])
        self.assertEqual(questions['identifier']['episodes'], ['ep_id'])
        self.assertEqual(questions['path']['needle'], '/srv/app/widgets/loader.py')
        self.assertEqual(questions['error']['episodes'], ['ep_id'])
        self.assertEqual(questions['en']['episodes'], ['ep_en'])
        self.assertIn(questions['en']['needle'].lower(), self.docs['ep_en'].lower())

    def test_a_topic_the_corpus_did_discuss_is_no_negative(self):
        made = self.build(negatives=['billing reconciliation pipeline', 'sourdough hydration ratio'])
        needles = [q['needle'] for q in made['questions'] if q['class'] == 'negative']
        self.assertNotIn('billing reconciliation pipeline', needles)
        self.assertIn('sourdough hydration ratio', needles)

    def test_a_source_id_is_asked_of_a_manual_recall_only(self):
        made = self.build()
        self.assertTrue(all(q['modes'] == ['manual'] for q in made['questions'] if q['class'] == 'source_id'))
        report = A.run(self.cfg, made, store=self.store, modes=('auto',), engine=A.Replay({}))
        self.assertNotIn('source_id', {r['class'] for r in report['modes']['auto']['results']})

    def test_a_handle_is_asked_in_words(self):
        self.assertIn('media:' + 'a' * 12, A._question('media_handle', 'media:' + 'a' * 12))
        self.assertGreater(len(A._question('media_handle', 'media:' + 'a' * 12).split()), 3)

    def test_an_episode_not_yet_retained_is_asked_about_and_a_miss_says_so(self):
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='pending' WHERE document_id='ep_id'")
        made = self.build()
        waiting = [q for q in made['questions'] if q['class'] == 'unretained']
        self.assertTrue(waiting)
        self.assertEqual(waiting[0]['episodes'], ['ep_id'])
        question = {**waiting[0], 'query': 'nothing matches this at all', 'needle': 'zzz'}
        report = A.run(self.cfg, {'questions': [question]}, store=self.store, modes=('manual',), engine=A.Replay({}))
        self.assertEqual(report['modes']['manual']['summary']['misses'], {'not_retained': 1})

    def test_an_episode_not_retained_that_holds_the_words_counts_as_found(self):
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='pending' WHERE document_id='ep_id'")
        question = {'id': 'x', 'class': 'identifier', 'query': 'What happened with flaky_widget_loader earlier?', 'needle': 'flaky_widget_loader',
                    'episodes': ['ep_none'], 'sessions': [], 'source': None, 'scope': self.scope.as_dict()}
        report = A.run(self.cfg, {'questions': [question]}, store=self.store, modes=('manual',), engine=A.Replay({}))
        self.assertEqual(report['modes']['manual']['results'][0]['rank'], 1)

    def test_a_paraphrase_is_answered_by_any_episode_of_the_same_statement(self):
        self.add_episode('ep_twin', text='twin')
        with self.store.tx() as db:
            db.execute('UPDATE episodes SET scope_key=?', (scope_key(self.scope),))
            db.execute('UPDATE episodes SET doc_json=? WHERE episode_id=?', (json.dumps({'title': 't', 'text': self.docs['ep_en'] + 'and more'}), 'ep_twin'))
        question = {'id': 'x', 'class': 'paraphrase_en', 'query': 'billing reconciliation pipeline staged rollback', 'needle': None, 'episodes': ['ep_none'], 'sessions': [],
                    'source': 'cccccccccccc', 'scope': self.scope.as_dict()}
        question['episodes'] = ['ep_en']
        report = A.run(self.cfg, {'questions': [question]}, store=self.store, modes=('manual',), engine=A.Replay({}))
        self.assertEqual(report['modes']['manual']['results'][0]['held_by'], 2)

    def test_a_paraphrase_keeps_the_store_s_answer(self):
        questions = A._paraphrased([{'episode': 'ep_cn', 'session': 's', 'scope': {}, 'doc': {'text': self.docs['ep_cn']}}], 3, None, self.cfg,
                                   ask=lambda statement: '那个并发超时的问题后来怎么解决的？')
        self.assertEqual([(q['class'], q['episodes']) for q in questions], [('paraphrase_zh', ['ep_cn'])])


class Run(Fixture, unittest.TestCase):
    def report(self, **kw):
        return A.run(self.cfg, self.build(), store=self.store, modes=('manual',), **kw)

    def test_a_run_writes_nothing_and_scores_every_class(self):
        snapshot = lambda: [tuple(r) for t in ('episodes', 'deliveries', 'evidence', 'lineage') for r in self.store.q(f'SELECT * FROM {t} ORDER BY 1')]
        before = snapshot()
        report = self.report(engine=A.Replay({}))
        self.assertEqual(snapshot(), before)
        summary = report['modes']['manual']['summary']
        self.assertIn('all_positive', summary)
        self.assertEqual(summary['negative']['came_back_empty'], 1.0)
        self.assertGreaterEqual(summary['identifier']['n'], 1)

    def test_replay_gives_what_the_engine_gave(self):
        recording = self.path / 'engine.json'
        A.run(self.cfg, self.build(), store=self.store, modes=('manual',), engine=self.hs, record=str(recording))
        answers = json.loads(recording.read_text())
        self.assertTrue(answers)
        replay = A.Replay(answers)
        report = A.run(self.cfg, self.build(), store=self.store, modes=('manual',), engine=replay, diagnose=False)
        self.assertEqual(replay.missing, 0)
        self.assertGreater(report['modes']['manual']['summary']['all_positive']['n'], 3)

    def test_a_miss_says_where_it_fell_out(self):
        question = {'id': 'x', 'class': 'identifier', 'query': 'nothing matches this at all', 'needle': 'zzz', 'episodes': ['ep_none'], 'sessions': ['s'],
                    'source': None, 'scope': self.scope.as_dict()}
        report = A.run(self.cfg, {'questions': [question]}, store=self.store, modes=('manual',), engine=A.Replay({}))
        self.assertEqual(report['modes']['manual']['results'][0]['lost'], 'not_offered')


if __name__ == '__main__':
    unittest.main()
