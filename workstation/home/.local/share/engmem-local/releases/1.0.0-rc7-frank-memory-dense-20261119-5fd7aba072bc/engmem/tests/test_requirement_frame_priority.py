"""Requirement states lead a recall frame only when the query asks about requirements (2026-10-18).

Open requirements of every session were packed first into every manual frame; six of them took 9.9k of a 10k budget
and relevant_history came back empty, so a recall could never answer from history."""
import os
import unittest
from unittest.mock import patch

from engmem.tests import test_retrieval_code_frame as code_frame
from engmem.tokens import TokenCounter

# The packaged pinned tokenizers (deployment path); without them frame counting cannot run at all.
FRAME_TOKENIZER = os.environ.get('ENGMEM_FRAME_TOKENIZER', '/srv/homelab/engineering-memory/engine/frame-tokenizer.json')


@unittest.skipUnless(os.path.exists(FRAME_TOKENIZER), 'pinned frame tokenizer not installed')
class RequirementFramePriority(code_frame.CodeFrameActualTokenizer):
    def setUp(self):
        super().setUp()
        self.router.counter = TokenCounter(FRAME_TOKENIZER)

    def requirement_items(self, count=6):
        items = []
        for i in range(count):
            ref = {**self.scope.as_dict(), 'evidence_id': f'ev_req_{i}', 'source_system': 'opencode_projection',
                   'source_record_id': f'ses_other_{i}:obligation:{i}', 'source_hash': 'e' * 64,
                   'canonical_session_id': f'ses_other_{i}', 'event_time': None, 'evidence_class': 'REQUIREMENT_STATUS'}
            items.append(({'kind': 'requirement', 'status': 'waiting', 'session': f'ses_other_{i}',
                           'authority': 'core_obligation_log', 'reason': 'resume condition ' + 'x' * 180,
                           'requirement': 'download the video at https://example.invalid/' + str(i) * 120}, [ref]))
        return items

    def packed(self, query, budget):
        with patch.object(type(self.router), 'requirements', lambda _self, *a, **k: self.requirement_items()):
            frame, _ = self.router.frame(self.scope, query, mode='manual', code_root=str(self.root), budget=budget)
        return frame

    def test_unasked_requirements_never_displace_the_answer(self):
        frame = self.packed('why did generateID callers differ?', 1800)
        self.assertEqual(len(frame['current_code_context']), 1)
        self.assertLessEqual(frame['budget']['used_tokens'], 1800)

    def test_asked_requirements_still_come_first(self):
        frame = self.packed('which requirements are still open? why did generateID callers differ?', 1800)
        self.assertTrue(frame['current_facts'])
        self.assertEqual(frame['current_facts'][0]['session'], 'ses_other_0')


for _name in [n for n in vars(code_frame.CodeFrameActualTokenizer) if n.startswith('test_')]:
    setattr(RequirementFramePriority, _name, None)


if __name__ == '__main__':
    unittest.main()
