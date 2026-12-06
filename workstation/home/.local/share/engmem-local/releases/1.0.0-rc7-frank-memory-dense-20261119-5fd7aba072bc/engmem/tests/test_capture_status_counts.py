"""Capture's status file reads the store-wide counts again at most once a minute; each write says when they were read."""
import unittest

from engmem.cli import STATUS_COUNTS_SECONDS, _counts_every


class Store:
    def __init__(self):
        self.reads = 0

    def counts(self):
        self.reads += 1
        return {"evidence_total": self.reads}


class StatusCounts(unittest.TestCase):
    def test_the_counts_are_read_again_only_after_their_interval(self):
        store, now = Store(), [100.0]
        counts = _counts_every(store, clock=lambda: now[0])
        first = counts()
        now[0] += STATUS_COUNTS_SECONDS - 1
        self.assertEqual(counts(), first)
        self.assertEqual(store.reads, 1)
        now[0] += 1
        value, at = counts()
        self.assertEqual((value, store.reads), ({"evidence_total": 2}, 2))
        self.assertGreaterEqual(at, first[1])


if __name__ == "__main__":
    unittest.main()
