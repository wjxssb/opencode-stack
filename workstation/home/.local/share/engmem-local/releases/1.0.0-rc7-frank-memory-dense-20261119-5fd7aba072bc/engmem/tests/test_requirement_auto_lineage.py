"""Automatic recall lists only the recalling session's lineage's requirements; manual recall the whole scope when it asks about
requirements, and otherwise those it is about (2026-10-30, 2026-11-05).

Measured on frank (/home/frank is one shared scope): 110 of 350 automatic content frames carried requirement items,
271 of their 287 items came from other sessions (p50 2.1 days, max 14.7 days old), and one abandoned probe session's
'open' item ("父级审计完成，已授权自主恢复 ...") was injected 107 times, led by any query with now/current/当前.
"""
import time
import unittest
from unittest.mock import patch

from engmem.retrieval import Router
from engmem.tests import test_retrieval_production as production

QUERY = 'which model should real runs use now, glm-5.3-flash, never Qwen?'


class AutomaticRequirements(unittest.TestCase):
    add_episode = production.Retrieval.add_episode
    tearDown = production.Retrieval.tearDown
    setUp = production.Retrieval.setUp

    def items(self, scope, at, *, limit=6, knowledge_cutoff=None, sessions=None):
        self.asked.append(sessions)
        out = []
        for sid, text in (('ses_probe', '父级审计完成，已授权自主恢复； reopen继续课程覆盖'), ('ses1', 'finish the Aurora migration')):
            if sessions is None or sid in sessions:
                ref = {**self.scope.as_dict(), 'evidence_id': 'ev_req_' + sid, 'source_system': 'opencode_projection',
                       'source_record_id': sid + ':obligation:1', 'source_hash': 'e' * 64, 'canonical_session_id': sid,
                       'event_time': None, 'evidence_class': 'REQUIREMENT_STATUS'}
                out.append(({'kind': 'requirement', 'status': 'open', 'session': sid, 'authority': 'core_obligation_log',
                             'requirement': text}, [ref]))
        return out

    def recall(self, mode, session_id='ses1', query=QUERY):
        self.asked = []
        self.router._lexical(wait=True)
        with patch.object(Router, 'requirements', lambda _router, *a, **k: self.items(*a, **k)):
            frame, _ = self.router.frame(self.scope, query, mode=mode,
                                         binding={'directory': str(self.path), 'session_id': session_id})
        return frame, [i.get('session') for i in frame['current_facts'] if i.get('kind') == 'requirement']

    def test_automatic_recall_lists_its_own_lineage_only(self):
        frame, sessions = self.recall('auto')
        self.assertEqual(self.asked, [{'ses1'}])
        self.assertEqual(sessions, ['ses1'])
        self.assertNotIn('已授权', str(frame))

    def test_a_child_session_sees_its_parents_requirements(self):
        with self.store.tx() as db:
            db.execute("INSERT INTO sessions(session_id, scope_key, directory, parent_id, info_json) VALUES "
                       "('ses_child','k','/x','ses1','{}')")
        self.recall('auto', session_id='ses_child')
        self.assertEqual(self.asked, [{'ses_child', 'ses1'}])

    def test_a_manual_recall_about_requirements_lists_the_whole_scope(self):
        _, sessions = self.recall('manual', query='which requirements are still open?')
        self.assertEqual(self.asked, [None])
        self.assertEqual(sorted(sessions), ['ses1', 'ses_probe'])

    def test_any_other_manual_recall_lists_only_those_it_is_about(self):
        _, sessions = self.recall('manual')
        self.assertEqual(sessions, [])
        _, sessions = self.recall('manual', query='what about the Aurora migration?')
        self.assertEqual(sessions, ['ses1'])

    def test_a_recall_about_nothing_comes_back_empty(self):
        self.hs.facts.clear()
        frame, _ = self.recall('manual', query='what did we conclude about sourdough hydration ratio?')
        self.assertEqual(frame['status'], 'empty')


if __name__ == '__main__':
    unittest.main()
