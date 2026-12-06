"""The bridge's verified-snapshot cache keys on the whole lineage (memory audit 2026-10-18 P1).

A fake owner keeps the real contract: every session has its own journal state and probe value, a full snapshot of
a child lists its ancestors with their state, and probe() of several sessions is one consistent read. Each case
changes an ancestor (or the lineage) between, or during, reads and requires the next read to see it: zero stale
acceptance. TTL never decides correctness here: every case runs well inside SNAPSHOT_REUSE_S.
"""
import json
import threading
import unittest
from unittest.mock import patch

from engmem import bridge
from engmem.sources.owner import SUMMARY


class Owner:
    def __init__(self):
        self._remote_lock = threading.RLock()
        self.expected = {"owner_id": "fixture", "epoch": 1}
        # session -> state; "parent" builds the lineage
        self.sessions = {
            "ses_root": {"rev": 1, "deleted": False, "private": False, "scope": "/w", "parent": None},
            "ses_parent": {"rev": 1, "deleted": False, "private": False, "scope": "/w", "parent": "ses_root"},
            "ses_child": {"rev": 1, "deleted": False, "private": False, "scope": "/w", "parent": "ses_parent"},
        }
        self.full_reads = 0
        self.during_read = None  # a change applied while a full snapshot is being read

    def probe(self, session_ids):
        rows = [[sid, self.sessions.get(sid)] for sid in session_ids]
        return json.dumps(rows, sort_keys=True)

    def snapshot(self, session_id, consumer=None):
        self.full_reads += 1
        state = json.loads(json.dumps(self.sessions))  # what the read saw, before any concurrent change
        if self.during_read:
            change, self.during_read = self.during_read, None
            change(self)
        ancestors, sid = [], state[session_id]["parent"]
        while sid:
            ancestors.append({"session_id": sid, "watermark": {"revision": state[sid]["rev"]},
                              "deleted": state[sid]["deleted"], "private": state[sid]["private"], "scope": state[sid]["scope"]})
            sid = state[sid]["parent"]
        return {"session_id": session_id, "watermark": {"revision": state[session_id]["rev"]},
                "scope": state[session_id]["scope"], "ancestors": ancestors, "ancestry_privacy_complete": True}


def changed(owner, sid, **fields):
    owner.sessions[sid].update(fields)
    owner.sessions[sid]["rev"] += 1


class LineageCache(unittest.TestCase):
    def setUp(self):
        self.owner = bridge.reuse_verified_snapshots(Owner())

    def read(self):
        return self.owner.snapshot("ses_child", SUMMARY)

    def warm(self):
        """First read learns the lineage (never cached); the second is verified across it and cached."""
        self.read()
        self.read()
        reads = self.owner.full_reads
        self.read()
        self.assertEqual(self.owner.full_reads, reads, "an unchanged lineage is served from cache")

    def ancestor(self, result, sid):
        return next(a for a in result["ancestors"] if a["session_id"] == sid)

    def test_first_read_of_a_child_is_never_cached(self):
        self.read()
        reads = self.owner.full_reads
        self.read()
        self.assertEqual(self.owner.full_reads, reads + 1)

    def test_transient_probe_failure_never_serves_cache_but_does_not_destroy_retained_bytes(self):
        self.warm(); reads = self.owner.full_reads
        with patch.object(self.owner, 'probe', side_effect=RuntimeError('temporarily unavailable')):
            self.read()
        self.assertEqual(self.owner.full_reads, reads + 1, 'unverified bytes were not served')
        self.read()
        self.assertEqual(self.owner.full_reads, reads + 1, 'the next fresh probe can verify retained bytes')

    def test_fresh_verified_use_refreshes_idle_retention(self):
        with patch.object(bridge.time, 'monotonic', return_value=100): self.warm()
        reads = self.owner.full_reads
        for now in (145, 190, 235):
            with patch.object(bridge.time, 'monotonic', return_value=now): self.read()
        self.assertEqual(self.owner.full_reads, reads)
        with patch.object(bridge.time, 'monotonic', return_value=400): self.read()
        self.assertEqual(self.owner.full_reads, reads + 1, 'idle entries do expire')

    def test_snapshot_over_byte_budget_keeps_exact_reads_instead_of_retaining_it(self):
        with patch.object(bridge, 'SNAPSHOT_REUSE_BYTES', 1):
            expected = self.read()
            for _ in range(3):
                self.assertEqual(self.read(), expected)
            self.assertEqual(self.owner.full_reads, 4)

    def test_parent_delete_is_seen_although_the_child_is_unchanged(self):
        self.warm()
        changed(self.owner, "ses_parent", deleted=True)
        self.assertTrue(self.ancestor(self.read(), "ses_parent")["deleted"])

    def test_grandparent_privacy_and_scope_changes_are_seen(self):
        self.warm()
        changed(self.owner, "ses_root", private=True)
        self.assertTrue(self.ancestor(self.read(), "ses_root")["private"])
        self.warm()
        changed(self.owner, "ses_root", scope="/other")
        self.assertEqual(self.ancestor(self.read(), "ses_root")["scope"], "/other")

    def test_reparent_is_seen(self):
        self.owner.sessions["ses_other"] = {"rev": 1, "deleted": True, "private": False, "scope": "/w", "parent": None}
        self.warm()
        changed(self.owner, "ses_child", parent="ses_other")
        result = self.read()
        self.assertEqual([a["session_id"] for a in result["ancestors"]], ["ses_other"])
        self.assertTrue(result["ancestors"][0]["deleted"])

    def test_ancestor_reparent_is_seen(self):
        self.owner.sessions["ses_new_root"] = {"rev": 1, "deleted": False, "private": True, "scope": "/w", "parent": None}
        self.warm()
        changed(self.owner, "ses_parent", parent="ses_new_root")
        result = self.read()
        self.assertEqual([a["session_id"] for a in result["ancestors"]], ["ses_parent", "ses_new_root"])
        self.assertTrue(result["ancestors"][1]["private"])

    def test_epoch_rotation_is_seen(self):
        self.warm()
        reads = self.owner.full_reads
        self.owner.expected = {"owner_id": "fixture", "epoch": 2}
        self.read()
        self.assertEqual(self.owner.full_reads, reads + 1)

    def test_a_change_during_the_read_is_not_cached(self):
        self.read()  # lineage known
        self.owner.during_read = lambda owner: changed(owner, "ses_parent", deleted=True)
        stale = self.read()
        self.assertFalse(self.ancestor(stale, "ses_parent")["deleted"], "this read saw the parent before its deletion")
        # The read that raced the deletion must not be served again.
        self.assertTrue(self.ancestor(self.read(), "ses_parent")["deleted"])

    def test_a_tombstone_racing_each_transition(self):
        for moment in ("before_probe", "during_read", "after_cache"):
            with self.subTest(moment=moment):
                self.owner = bridge.reuse_verified_snapshots(Owner())
                if moment == "before_probe":
                    changed(self.owner, "ses_parent", deleted=True)
                    self.read()
                elif moment == "during_read":
                    self.read()
                    self.owner.during_read = lambda owner: changed(owner, "ses_parent", deleted=True)
                    self.read()
                else:
                    self.warm()
                    changed(self.owner, "ses_parent", deleted=True)
                self.assertTrue(self.ancestor(self.read(), "ses_parent")["deleted"])

    def test_other_consumers_always_read_fresh(self):
        self.warm()
        reads = self.owner.full_reads
        self.owner.snapshot("ses_child", None)
        self.assertEqual(self.owner.full_reads, reads + 1)


class IncompleteAncestry(unittest.TestCase):
    def test_never_cached(self):
        class Partial(Owner):
            def snapshot(self, session_id, consumer=None):
                result = super().snapshot(session_id, consumer)
                result["ancestry_privacy_complete"] = False
                return result
        owner = bridge.reuse_verified_snapshots(Partial())
        for _ in range(3):
            owner.snapshot("ses_child", SUMMARY)
        self.assertEqual(owner.full_reads, 3)


if __name__ == "__main__":
    unittest.main()
