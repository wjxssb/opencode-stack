"""Budget refusal must happen while consuming owner rows, before fetchall."""
import json
import unittest

from engmem.sources.owner import OwnerExportError, OwnerSnapshotReader, digest_bytes
from engmem.tests import test_owner_export as fixtures


class TrackedCursor:
    def __init__(self, cursor, counts, kind):
        self.cursor, self.counts, self.kind = cursor, counts, kind

    def __iter__(self):
        return self

    def __next__(self):
        row = next(self.cursor)
        self.counts[self.kind] = self.counts.get(self.kind, 0) + 1
        return row

    def fetchall(self):
        raise AssertionError("owner rows must be budgeted before materialization")

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class TrackedConnection:
    def __init__(self, db, counts):
        self.db, self.counts = db, counts

    @property
    def row_factory(self):
        return self.db.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self.db.row_factory = value

    def execute(self, sql, args=()):
        cursor = self.db.execute(sql, args)
        if "FROM session_message WHERE session_id=? ORDER BY seq LIMIT ?" in sql:
            return TrackedCursor(cursor, self.counts, "messages")
        if "FROM kv WHERE key>=? AND key<? ORDER BY key LIMIT ?" in sql:
            return TrackedCursor(cursor, self.counts, "journal")
        return cursor

    def __getattr__(self, name):
        return getattr(self.db, name)


class OwnerStreamBudgetTests(unittest.TestCase):
    rows = 64
    padding = "x" * 8192

    def fixture(self, version):
        cls = fixtures.OwnerSnapshotTests if version == 1 else fixtures.OwnerEpochSnapshotTests
        fixture = cls("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if version == 2:
            fixture.session()
        return fixture, "ses_test" if version == 1 else "ses_epoch"

    def track(self, reader):
        counts = {}
        original = reader._open
        reader._open = lambda ids: TrackedConnection(original(ids), counts)
        return counts

    def fill_messages(self, fixture, sid):
        fixture.db.execute("DELETE FROM session_message")
        data = json.dumps({"text": self.padding}, separators=(",", ":"))
        fixture.db.executemany("INSERT INTO session_message VALUES(?,?,?,?,?,?,?)",
                              [("msg_" + str(i), sid, "user", i, 1, 1, data)
                               for i in range(self.rows)])
        fixture.db.commit()

    def fill_journal(self, fixture, version, sid):
        if version == 2:
            for _ in range(self.rows):
                fixture.append(padding=self.padding)
            return
        scope = dict(account_id="a", project_id="p", workspace_id="w", repo_id=None,
                     branch=None, worktree_id="w", trust_domain="fixture")
        observation = {"status": "ATTESTED", "scope": scope}
        previous = None
        for revision in range(1, self.rows + 1):
            body = {"schema": 1, "session_id": sid, "revision": revision,
                    "event_seq": revision - 1, "event_type": "session.synthetic",
                    "previous_sha256": previous, "scope_observation": observation,
                    "coverage_start": {"prior_history_available": True}, "padding": self.padding}
            previous = digest_bytes(json.dumps(body, separators=(",", ":")).encode())
            raw = json.dumps({**body, "sha256": previous}, separators=(",", ":"))
            fixture.db.execute("INSERT INTO kv VALUES(?,?)",
                               (f"owner-evidence/v1/{sid}/entry/{revision:016}", raw))
        head = {"revision": self.rows, "sha256": previous, "event_seq": self.rows - 1,
                "scope_observation": observation}
        fixture.db.execute("INSERT INTO kv VALUES(?,?)",
                           (f"owner-evidence/v1/{sid}/head", json.dumps(head)))
        fixture.db.execute("UPDATE event_sequence SET seq=? WHERE aggregate_id=?",
                           (self.rows - 1, sid))
        fixture.db.commit()

    def reader(self, fixture, version, **limits):
        return OwnerSnapshotReader(fixture.path, epoch=fixture.epoch if version == 2 else None,
                                   **limits)

    def test_message_byte_refusal_stops_cursor_early_v1_and_v2(self):
        for version in (1, 2):
            with self.subTest(version=version):
                fixture, sid = self.fixture(version)
                self.fill_messages(fixture, sid)
                reader = self.reader(fixture, version, max_bytes=32768)
                counts = self.track(reader)
                with self.assertRaisesRegex(OwnerExportError, "^snapshot_byte_budget$"):
                    reader.snapshot(sid)
                self.assertLessEqual(counts["messages"], 4)
                self.assertLess(counts["messages"], self.rows)
                self.assertEqual(counts.get("journal", 0), 0)

    def test_journal_byte_refusal_stops_cursor_early_v1_and_v2(self):
        for version in (1, 2):
            with self.subTest(version=version):
                fixture, sid = self.fixture(version)
                self.fill_journal(fixture, version, sid)
                reader = self.reader(fixture, version, max_bytes=32768)
                counts = self.track(reader)
                with self.assertRaisesRegex(OwnerExportError, "^snapshot_byte_budget$"):
                    reader.snapshot(sid)
                self.assertLessEqual(counts["journal"], 5)
                self.assertLess(counts["journal"], self.rows)

    def test_row_refusal_only_consumes_limit_plus_one_v1_and_v2(self):
        for version in (1, 2):
            with self.subTest(version=version):
                fixture, sid = self.fixture(version)
                self.fill_messages(fixture, sid)
                reader = self.reader(fixture, version, max_rows=2)
                counts = self.track(reader)
                with self.assertRaisesRegex(OwnerExportError, "^snapshot_row_budget$"):
                    reader.snapshot(sid)
                self.assertEqual(counts["messages"], 3)

    def test_journal_refusal_only_consumes_limit_plus_one_v1_and_v2(self):
        for version in (1, 2):
            with self.subTest(version=version):
                fixture, sid = self.fixture(version)
                self.fill_journal(fixture, version, sid)
                reader = self.reader(fixture, version, max_journal=2)
                counts = self.track(reader)
                with self.assertRaisesRegex(OwnerExportError, "^snapshot_journal_budget$"):
                    reader.snapshot(sid)
                self.assertEqual(counts["journal"], 3)

    def test_complete_under_budget_replay_keeps_all_rows_and_privacy_v1_and_v2(self):
        for version in (1, 2):
            with self.subTest(version=version):
                fixture, sid = self.fixture(version)
                if version == 1:
                    fixture.journal()
                else:
                    fixture.append(row=fixture.row("private original"))
                    fixture.append(row=fixture.row("public revised"))
                    fixture.append(row=fixture.row("public revised"), op="delete")
                plain = self.reader(fixture, version).snapshot(sid)
                reader = self.reader(fixture, version)
                counts = self.track(reader)
                actual = reader.snapshot(sid)
                stable = lambda value: {k: v for k, v in value.items() if k != "observed_at"}
                self.assertEqual(stable(actual), stable(plain))
                self.assertEqual(counts["journal"], 1 if version == 1 else 4)
                self.assertEqual(actual["gaps"], [])
                if version == 2:
                    self.assertTrue(actual["privacy_complete"])
                    self.assertIn("private original", json.dumps(actual["privacy_inputs"]))
                    self.assertEqual(actual["message_rows"], [])


if __name__ == "__main__":
    unittest.main()
