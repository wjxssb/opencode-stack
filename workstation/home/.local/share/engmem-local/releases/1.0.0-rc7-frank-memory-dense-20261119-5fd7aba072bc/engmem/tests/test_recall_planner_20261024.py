"""Planner and provider gating of automatic recall (2026-10-24).

Measured on 1550 automatic recalls (2026-10-22..24): 290 ended empty at the zero tier because the query had no intent
word, 71 ran no provider because "code" was the only intent, and 123 ended "unavailable" because "procedure" was the
only intent and the procedure provider is not configured on this host. Now every retrieving automatic recall runs the
history lane, a query without intent words gets the small tier, an unconfigured procedure provider is a policy (a
warning) for automatic recall, and a short query is extended with the session's previous user messages.
"""
import unittest

from engmem.retrieval import SHORT_QUERY_CONTEXT_CHARS, choose_tier, extend_short_query, intents
from engmem.tests import test_retrieval_production as production

TIERS = {'t0': 0, 't1': 1800, 't2': 2400, 't3': 5000}


class Planner(unittest.TestCase):
    def test_topical_no_intent_query_gets_the_small_tier_chatter_stays_zero(self):
        # a no-intent query that names a topic (>= 3 distinct terms) now retrieves at t1
        self.assertEqual(choose_tier([], TIERS, 'auto', terms_count=5), ('t1', 1800))
        self.assertEqual(choose_tier(['code'], TIERS, 'auto', terms_count=5), ('t1', 1800))
        # genuine chatter (too few terms) stays the zero tier and runs no provider
        self.assertEqual(choose_tier([], TIERS, 'auto', terms_count=1), ('t0', 0))
        self.assertEqual(choose_tier([], TIERS, 'auto', terms_count=0), ('t0', 0))
        self.assertEqual(choose_tier(['procedure'], TIERS, 'auto', terms_count=5), ('t2', 2400))
        self.assertEqual(choose_tier(['episodic', 'procedure'], TIERS, 'auto', terms_count=5), ('t3', 5000))
        # manual recall keeps its tiers regardless of term count
        self.assertEqual(choose_tier([], TIERS, 'manual', terms_count=1), ('t2', 2400))
        self.assertEqual(choose_tier(['code'], TIERS, 'manual', terms_count=1), ('t3', 5000))

    def test_short_query_is_extended_with_previous_user_messages_newest_last(self):
        rows = [{'type': 'user', 'seq': 1, 'data': {'text': 'inspect the Aurora migration receipts'}},
                {'type': 'assistant', 'seq': 2, 'data': {'text': 'done'}},
                {'type': 'user', 'seq': 3, 'data': {'text': 'continue'}}]
        self.assertEqual(extend_short_query('continue', rows), 'continue\ninspect the Aurora migration receipts')
        self.assertEqual(extend_short_query('继续', rows), '继续\ninspect the Aurora migration receipts\ncontinue')
        long_query = 'why did the Aurora migration fail earlier'
        self.assertEqual(extend_short_query(long_query, rows), long_query)
        self.assertEqual(extend_short_query('ok', []), 'ok')
        self.assertEqual(extend_short_query('ok', [{'type': 'user', 'seq': 1, 'data': {'text': ' ok '}}]), 'ok')
        self.assertEqual(extend_short_query('ok', [{'type': 'user', 'seq': 1, 'data': {'text': None}}, {'type': 'user'}, 'junk']), 'ok')

    def test_extension_is_bounded(self):
        rows = [{'type': 'user', 'seq': i, 'data': {'text': ('word%d ' % i) * 200}} for i in range(5)]
        extended = extend_short_query('ok', rows)
        self.assertLessEqual(len(extended), len('ok') + 2 + 2 * SHORT_QUERY_CONTEXT_CHARS)
        self.assertTrue(extended.startswith('ok\n'))
        self.assertIn('word4', extended)  # the newest previous message is always part of it

    def test_intent_words_unchanged(self):
        self.assertEqual(intents('Aurora migration staged'), [])
        self.assertEqual(intents('Aurora migration staged deploy'), ['procedure'])
        self.assertEqual(intents('Aurora migration staged callers'), ['code'])


class AutomaticHistory(unittest.TestCase):
    """The production retrieval fixture (store, real tokenizer, one acked episode), automatic mode."""
    add_episode = production.Retrieval.add_episode
    tearDown = production.Retrieval.tearDown
    setUp = production.Retrieval.setUp

    def auto(self, query, mode='auto'):
        return self.router.frame(self.scope, query, mode=mode, binding={'directory': str(self.path), 'session_id': 'ses1'})

    def test_history_runs_for_a_query_without_intent_words(self):
        frame, metrics = self.auto('Aurora migration staged')
        self.assertEqual(metrics['intents'], [])
        self.assertEqual(metrics['tier'], 't1')
        self.assertEqual(metrics['providers']['history']['state'], 'completed')
        self.assertEqual(frame['status'], 'available')
        self.assertTrue(frame['relevant_history'])
        self.assertEqual(self.hs.calls, 1)  # episodes lane only: claims stay an episodic matter

    def test_code_only_query_runs_history(self):
        self.router.r['auto_code_deadline_seconds'] = 0
        frame, metrics = self.auto('Aurora migration staged callers')
        self.assertEqual(metrics['intents'], ['code'])
        self.assertIn('history', metrics['providers'])
        self.assertEqual(frame['status'], 'available')
        self.assertIn('code_not_in_automatic_recall', frame['warnings'])

    def test_procedure_only_query_without_a_provider_is_a_policy_for_automatic_recall(self):
        self.router.r['auto_code_deadline_seconds'] = 0
        frame, metrics = self.auto('Aurora migration staged deploy')
        self.assertEqual(metrics['intents'], ['procedure'])
        self.assertEqual(frame['status'], 'available')
        self.assertIn('procedures_not_configured', frame['warnings'])
        self.assertNotIn('procedures_unavailable:provider_not_configured', frame['warnings'])
        # nothing found is "empty", never "unavailable"
        self.hs.facts.clear()
        frame, _ = self.auto('Aurora migration staged deploy')
        self.assertEqual(frame['status'], 'empty')

    def test_manual_recall_still_reports_the_missing_procedure_provider(self):
        frame, _ = self.auto('Aurora migration staged deploy', mode='manual')
        self.assertEqual(frame['status'], 'partial')
        self.assertIn('procedures_unavailable:provider_not_configured', frame['warnings'])

    def test_private_query_still_retrieves_nothing(self):
        frame, metrics = self.auto('/private Aurora migration staged')
        self.assertEqual(metrics['tier'], 'excluded')
        self.assertEqual(frame['status'], 'empty')
        self.assertEqual(self.hs.calls, 0)


if __name__ == '__main__':
    unittest.main()
