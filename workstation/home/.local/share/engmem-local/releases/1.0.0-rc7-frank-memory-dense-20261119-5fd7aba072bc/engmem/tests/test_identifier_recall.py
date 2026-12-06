"""An exact queried identifier must survive a small frame ahead of similar histories."""
import json
import unittest
from engmem.tests import test_retrieval_production as R


class ExactIdentifierRecall(unittest.TestCase):
    setUp, tearDown, add_episode = R.Retrieval.setUp, R.Retrieval.tearDown, R.Retrieval.add_episode

    def prepare(self):
        for n in range(8):
            self.add_episode('ep_similar_'+str(n), text='Earlier recorded ticket ref-'+str(1000+n)+' codeword was a different value.')
        self.target=self.add_episode('ep_exact',text='Earlier recorded ticket ref-8f21c6. Codeword was precise-answer.')

    def recall(self, query='Earlier, which codeword was recorded for ticket ref-8f21c6?'):
        return self.router.frame(self.scope,query,mode='auto')[0]

    def test_exact_identifier_ranked_after_eight_semantic_hits_is_kept_in_auto_budget(self):
        self.prepare();frame=self.recall()
        self.assertEqual(frame['relevant_history'][0]['episode_id'],'ep_exact')
        self.assertIn('precise-answer',json.dumps(frame))
        self.assertLessEqual(frame['budget']['frame_tokens'],self.cfg['retrieval']['tiers']['t2'])

    def test_exact_identifier_cannot_resurrect_a_stale_backend_revision(self):
        self.prepare();self.hs.facts[-1]['metadata']['revision']='stale'
        self.assertNotIn('ep_exact',[x['episode_id'] for x in self.recall()['relevant_history']])

    def test_exact_identifier_cannot_resurrect_tombstoned_canonical_evidence(self):
        self.prepare()
        with self.store.tx() as db:self.store.add_tombstone(db,'session:'+self.target['canonical_session_id'],None,'deleted')
        self.assertNotIn('precise-answer',json.dumps(self.recall()))

    def test_query_without_identifiers_puts_what_holds_its_words_first(self):
        self.prepare();frame=self.recall('Earlier recorded ticket codeword history')
        self.assertTrue(frame['relevant_history'][0]['episode_id'].startswith('ep_similar_'))
