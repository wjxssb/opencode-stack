"""The vector lane's own guarantees: new lines first, a deleted line's vector gone from memory and disk whatever happened, a model out of memory when idle.

Needs numpy, which only the engine image's venv has:
  docker run --rm --network none --entrypoint /candidate/venv/bin/python -v <backend>:/code:ro -w /code -e PYTHONPATH=/code -e PYTHONDONTWRITEBYTECODE=1 <image> -m unittest engmem.tests.test_l1_vectors
"""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

try:
    import numpy
except ImportError:
    numpy = None

from engmem.l1_vectors import BATCH_EPISODES, Held, VectorIndex, digest_lines

SCOPE = "scope_a"


def line(word, n=0):
    return f"[{hashlib.sha256(f'{word}{n}'.encode()).hexdigest()[:12]} USER_DECLARED] User: this line is about {word}"


class Embedder:
    """One dimension per word it has seen: a search for a word finds lines holding it, and nothing else."""

    def __init__(self):
        self.calls = []

    def _vector(self, text):
        vector = numpy.zeros(4096, dtype=numpy.float32)
        for word in text.lower().split():
            vector[int(hashlib.sha256(word.encode()).hexdigest()[:6], 16) % 4096] = 1.0
        return vector / max(numpy.linalg.norm(vector), 1e-9)

    def passages(self, texts):
        self.calls.append(len(texts))
        return numpy.stack([self._vector(text) for text in texts])

    def queries(self, texts):
        return numpy.stack([self._vector(text) for text in texts])


class DenseCache:
    def __init__(self):
        self.calls, self.on_search, self.foreign = 0, None, False

    def available(self):
        return True

    def sync(self, matrix, rows):
        self.matrix, self.rows = matrix.copy(), list(rows)
        return 'snapshot-test'

    def search(self, vector, scope, limit, revision):
        self.calls += 1
        if self.on_search:
            self.on_search()
        if self.foreign:
            return [('foreign-episode', 'foreign-line', 1.)]
        scores = self.matrix @ vector
        top = numpy.argsort(-scores)
        return [(self.rows[i][0], self.rows[i][1], float(scores[i])) for i in top if self.rows[i][2] == scope][:limit]


@unittest.skipUnless(numpy is not None, "numpy is only in the engine image")
class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "store.db"
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE episodes (episode_id TEXT PRIMARY KEY, revision TEXT, status TEXT, scope_key TEXT, doc_json TEXT, updated_at REAL)")
        db.commit()
        db.close()
        self.time = 100.0
        self.embedder = Embedder()

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, episode, text, *, status="current", revision=None):
        self.time += 1
        db = sqlite3.connect(self.path)
        db.execute("INSERT OR REPLACE INTO episodes VALUES (?,?,?,?,?,?)",
                   (episode, revision or f"r{self.time}", status, SCOPE, json.dumps({"text": text}), self.time))
        db.commit()
        db.close()

    def remove(self, episode):
        db = sqlite3.connect(self.path)
        db.execute("DELETE FROM episodes WHERE episode_id=?", (episode,))
        db.commit()
        db.close()

    def test_remote_dense_snapshot_and_local_source_survive_update_and_withdrawal(self):
        self.put('a', line('pump'))
        self.put('b', line('garden'))
        remote = DenseCache()
        index = VectorIndex(self.path, self.root / 'index', self.embedder, remote_dense=remote)
        index.step()
        index.sync_remote()
        self.assertEqual(index.search('pump', SCOPE, 2)[0][0], 'a')
        self.assertEqual(index.dense_served, {'v100_node': 1, 'cpu': 0})
        self.put('a', line('changed'))
        index.step()
        index.search('pump', SCOPE, 2)
        self.assertEqual(remote.calls, 1)  # changed source never queries the old snapshot
        self.assertEqual(index.dense_served['cpu'], 1)
        index.sync_remote()
        self.assertEqual(index.search('changed', SCOPE, 2)[0][0], 'a')
        self.remove('a')
        index.reconcile()
        self.assertNotIn('a', [row[0] for row in index.search('changed', SCOPE, 2)])

    def test_remote_dense_racing_with_withdrawal_or_foreign_scope_falls_back(self):
        self.put('a', line('pump'))
        self.put('b', line('garden'))
        remote = DenseCache()
        index = VectorIndex(self.path, self.root / 'index', self.embedder, remote_dense=remote)
        index.step()
        index.sync_remote()
        remote.on_search = lambda: (self.remove('a'), index.reconcile())
        self.assertNotIn('a', [row[0] for row in index.search('pump', SCOPE, 2)])
        self.assertEqual(index.dense_served['cpu'], 1)
        remote.on_search, remote.foreign = None, True
        index.sync_remote()
        hits = index.search('garden', SCOPE, 2)
        self.assertEqual(hits[0][0], 'b')
        self.assertFalse(any(row[0] == 'foreign-episode' for row in hits))
        self.assertIsNone(index.remote_generation)

    def test_dense_tie_guard_preserves_synced_snapshot(self):
        from engmem.remote_models import RemoteUnavailable
        self.put('a', line('pump'))
        remote = DenseCache()
        index = VectorIndex(self.path, self.root / 'index', self.embedder, remote_dense=remote)
        index.step()
        index.sync_remote()
        synced = index.remote_generation
        def ambiguous(*args):
            raise RemoteUnavailable('DENSE_TIE_GUARD')
        remote.search = ambiguous
        self.assertEqual(index.search('pump', SCOPE, 2)[0][0], 'a')
        self.assertEqual(index.remote_generation, synced)
        self.assertEqual(index.dense_served, {'v100_node': 0, 'cpu': 1})
        index._drop('already-absent-episode')
        self.assertEqual(index.generation, synced, 'unchanged source must not trigger a full snapshot upload')

    def index(self):
        return VectorIndex(self.path, self.root / "vectors", self.embedder)

    def settle(self, index):
        for _ in range(200):
            if not index.step():
                return
        self.fail("never settled")

    def found(self, index, word):
        return {hit[0] for hit in index.search(word, SCOPE, 50) if hit[2] > .3}

    def on_disk(self):
        meta = json.loads((self.root / "vectors" / "index.json").read_text())
        return {row[0] for row in meta["rows"]}, numpy.load(self.root / "vectors" / "vectors.npy")

    def test_a_new_line_does_not_wait_for_a_build(self):
        for n in range(BATCH_EPISODES * 5):
            self.put(f"old{n}", line(f"history{n}"))
        index = self.index()
        index.step()
        self.assertFalse(index.ready)
        self.put("new", line("justsaid"))
        index.step()
        self.assertEqual(self.found(index, "justsaid"), {"new"})
        self.assertLess(len(index.by_episode), BATCH_EPISODES * 5, "the build was not finished, and it did not have to be")

    def test_a_backlog_after_the_build_says_so_again(self):
        self.put("first", line("first"))
        index = self.index()
        while not index.ready:
            index.step()
        for n in range(40):
            self.put(f"later{n}", line(f"later{n}"))
        index.step(limit=8)
        self.assertFalse(index.ready)
        while not index.ready:
            index.step(limit=8)
        self.assertTrue(index.ready)

    def test_the_build_still_finishes_and_says_when(self):
        for n in range(BATCH_EPISODES * 5 + 3):
            self.put(f"old{n}", line(f"history{n}"))
        index = self.index()
        self.assertFalse(index.ready)
        self.settle(index)
        self.assertTrue(index.ready)
        self.assertEqual(len(index.by_episode), BATCH_EPISODES * 5 + 3)

    def test_a_withdrawn_episode_never_comes_back_from_memory_or_disk(self):
        self.put("gone", line("secretword"))
        self.put("stays", line("otherword"))
        index = self.index()
        self.settle(index)
        self.assertEqual(self.found(index, "secretword"), {"gone"})
        index.save()
        rows, matrix = self.on_disk()
        self.assertIn("gone", rows)
        before = len(matrix)
        self.put("gone", "", status="deleted")
        self.settle(index)
        self.assertEqual(self.found(index, "secretword"), set())
        index.save()
        rows, matrix = self.on_disk()
        self.assertNotIn("gone", rows)
        self.assertEqual(len(matrix), before - 1)
        self.assertEqual(self.found(self.index(), "secretword"), set())

    def test_deleted_while_it_was_not_running(self):
        self.put("gone", line("secretword"))
        self.put("stays", line("otherword"))
        index = self.index()
        self.settle(index)
        index.save()
        self.assertIn("gone", self.on_disk()[0])
        self.put("gone", "", status="deleted")
        reloaded = self.index()
        self.assertEqual(self.found(reloaded, "secretword"), set(), "before any step: nothing old is served")
        self.assertNotIn("gone", self.on_disk()[0], "and it is off the disk from the start")

    def test_an_index_file_a_crash_left_empty_is_rebuilt_not_fatal(self):
        """2026-11-19: a reboot one second after a save left vectors.npy at 0 bytes. numpy answers that with EOFError, which the
        loader did not expect: the lane crashed on every start (474 times) and recall ran without vectors until a person looked."""
        self.put("kept", line("someword"))
        index = self.index()
        self.settle(index)
        index.save()
        self.assertEqual(len(self.on_disk()[1]), 1)
        for damage in (b"", b"\x93NUMPY\x01\x00", b"not an array at all"):
            (self.root / "vectors" / "vectors.npy").write_bytes(damage)
            reloaded = self.index()
            self.assertEqual(self.found(reloaded, "someword"), set(), "nothing is served from a file that could not be read")
            self.settle(reloaded)
            self.assertEqual(self.found(reloaded, "someword"), {"kept"}, "and the lines are embedded again from the store")
            reloaded.save()
            self.assertEqual(len(self.on_disk()[1]), 1)

    def test_a_save_reaches_the_disk_before_it_replaces_the_old_file(self):
        """The cause of that empty file: the new bytes were renamed over the old ones while still only in the page cache."""
        from unittest import mock
        import engmem.l1_vectors as module
        self.put("kept", line("someword"))
        index = self.index()
        self.settle(index)
        order = []
        real_fsync, real_replace = module.os.fsync, module.os.replace
        def fsync(fd):
            order.append(("fsync", Path(module.os.readlink(f"/proc/self/fd/{fd}")).name))
            return real_fsync(fd)
        def replace(source, target):
            order.append(("replace", Path(target).name))
            return real_replace(source, target)
        index.dirty = True
        with mock.patch.object(module.os, "fsync", fsync), mock.patch.object(module.os, "replace", replace):
            index.save()
        for name in ("vectors.npy", "index.json"):
            self.assertLess(order.index(("fsync", name + ".tmp")), order.index(("replace", name)), order)
        self.assertEqual(order[-1], ("fsync", "vectors"), "the directory entry is synced after both files are in place")

    def test_a_row_removed_outright_goes_too(self):
        self.put("gone", line("secretword"))
        self.put("stays", line("otherword"))
        index = self.index()
        self.settle(index)
        index.save()
        self.remove("gone")
        index.reconcile()
        self.assertEqual(self.found(index, "secretword"), set())
        index.save()
        self.assertNotIn("gone", self.on_disk()[0])
        self.remove("stays")
        reloaded = self.index()
        self.assertEqual(self.found(reloaded, "otherword"), set())
        self.assertEqual(self.on_disk()[0], set())

    def test_a_changed_episode_has_only_its_new_lines(self):
        self.put("ep", line("before"))
        index = self.index()
        self.settle(index)
        self.put("ep", line("after"))
        self.settle(index)
        self.assertEqual(self.found(index, "before"), set())
        self.assertEqual(self.found(index, "after"), {"ep"})

    def test_a_long_episode_is_embedded_a_small_batch_at_a_time(self):
        self.put("long", "\n".join(line("word", n) for n in range(40)))
        index = self.index()
        self.settle(index)
        self.assertEqual(self.embedder.calls, [16, 16, 8])

    def test_a_model_idle_leaves_memory_and_the_next_call_brings_it_back(self):
        now = [0.0]
        loads = []
        held = Held(lambda: loads.append(1) or object(), idle=900, clock=lambda: now[0])
        first = held.get()
        now[0] = 899
        self.assertFalse(held.sweep())
        self.assertIs(held.get(), first)
        now[0] = 899 + 900
        self.assertTrue(held.sweep())
        self.assertIsNone(held.value)
        self.assertIsNot(held.get(), first)
        self.assertEqual(len(loads), 2)

    def test_digest_lines_only_from_the_doc(self):
        self.assertEqual(len(digest_lines({"text": line("a") + "\nnot a line"})), 1)


if __name__ == "__main__":
    unittest.main()
