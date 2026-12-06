"""Task-aware routing (memory audit 2026-10-18 Phase 6): queries the plugin composes for continuation, reference and
retrospective turns reach a tier with recall; greetings and empty chatter stay t0."""
import unittest

from engmem.retrieval import intents, choose_tier

TIERS = {"t1": 800, "t2": 2000, "t3": 4000}


def tier(query, mode="auto"):
    return choose_tier(intents(query), TIERS, mode)[0]


class TaskAwareRouting(unittest.TestCase):
    def test_composed_queries_recall(self):
        composed = ("继续\nTask: 修复 visual runtime 的音频转写，listen.js 报错时要给出原因\n"
                    "Recent errors: Error: ENOENT /tmp/x.wav\nFiles: src/adapters/media/listen.js")
        self.assertIn(tier(composed), ("t2", "t3"))
        self.assertIn("episodic", intents("总结这次经验\nTask: 上线多模态候选版"))
        self.assertIn(tier("Summarize the lessons learned from this deploy"), ("t2", "t3"))
        self.assertIn(tier("复盘一下这次故障"), ("t2", "t3"))

    def test_chatter_stays_empty(self):
        for text in ("你好", "hi", "thanks", "好的"):
            self.assertEqual(tier(text), "t0", text)
        # A bare continuation without composed task context has nothing to search.
        self.assertEqual(tier("继续"), "t0")


if __name__ == "__main__":
    unittest.main()
