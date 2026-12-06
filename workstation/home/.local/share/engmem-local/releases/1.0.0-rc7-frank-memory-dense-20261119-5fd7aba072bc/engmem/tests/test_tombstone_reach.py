import tempfile
import unittest
from pathlib import Path

from engmem.store import Store


class TombstoneReach(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'store.db'
        self.store = Store(self.path);self.addCleanup(self.store.close)

    def mark(self, ref):
        with self.store.tx() as db:self.store.add_tombstone(db, ref, None, 'test')

    def test_each_marker_counts_for_its_own_session_only(self):
        self.mark('session:ses_a')
        self.mark('owner:epoch:ses_b:msg:hash')
        self.assertIsNotNone(self.store.newest_tombstone(['ses_a']))
        self.assertIsNotNone(self.store.newest_tombstone(['ses_b']))
        self.assertIsNone(self.store.newest_tombstone(['ses_c']))
        self.assertIsNotNone(self.store.newest_tombstone(['ses_c', 'ses_a']))

    def test_a_marker_that_cannot_be_traced_counts_for_everyone(self):
        self.assertIsNone(self.store.newest_tombstone(['ses_c']))
        self.mark('ev_nobody_holds')
        self.assertIsNotNone(self.store.newest_tombstone(['ses_c']))
        self.mark('owner:malformed')
        self.mark('episode:ep_nobody_holds:1')
        self.assertIsNotNone(self.store.newest_tombstone(['ses_d']))

    def test_a_descendant_in_another_session_carries_the_deletion_to_it(self):
        with self.store.tx() as db:self.store.add_lineage(db, 'owner:epoch:ses_child:msg:hash', 'session:ses_parent', 'derived')
        self.assertIsNone(self.store.newest_tombstone(['ses_child']))
        self.mark('session:ses_parent')
        self.assertIsNotNone(self.store.newest_tombstone(['ses_child']))

    def test_a_rolled_back_marker_is_not_remembered_and_the_next_is_not_missed(self):
        self.assertIsNone(self.store.newest_tombstone(['ses_a']))
        with self.assertRaises(ZeroDivisionError):
            with self.store.tx() as db:
                self.store.add_tombstone(db, 'session:ses_a', None, 'test')
                self.assertIsNotNone(self.store.newest_tombstone(['ses_other']))
                1 / 0
        self.assertIsNone(self.store.newest_tombstone(['ses_a']))
        self.mark('session:ses_b')
        self.assertIsNone(self.store.newest_tombstone(['ses_a']))
        self.assertIsNotNone(self.store.newest_tombstone(['ses_b']))

    def test_a_marker_from_another_process_is_seen(self):
        self.assertIsNone(self.store.newest_tombstone(['ses_a']))
        other = Store(self.path);self.addCleanup(other.close)
        with other.tx() as db:other.add_tombstone(db, 'session:ses_a', None, 'test')
        self.assertIsNotNone(self.store.newest_tombstone(['ses_a']))


if __name__ == '__main__':
    unittest.main()
