"""Private temporary-file boundaries, never a production T0/service test."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from publish_t0 import atomic_receipt, fresh_database


class T0ReceiptBoundary(unittest.TestCase):
    def test_atomic_receipt_is_complete_private_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/"epoch.json"
            original = b'{"epoch":"original"}\n'
            atomic_receipt(target, original)
            self.assertEqual(json.loads(target.read_text()), {"epoch": "original"})
            self.assertEqual(target.stat().st_mode & 0o777, 0o400)
            self.assertEqual(target.stat().st_nlink, 1)
            with self.assertRaises(FileExistsError):
                atomic_receipt(target, b'{"epoch":"replacement"}\n')
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["epoch.json"])

    def test_old_canonical_or_sop_rows_cannot_seed_production(self):
        for table in ("evidence", "versions"):
            with self.subTest(table=table), tempfile.TemporaryDirectory() as directory:
                target = Path(directory)/"state.db"
                with sqlite3.connect(target) as db:
                    db.execute('CREATE TABLE "'+table+'" (value TEXT)')
                    db.execute('INSERT INTO "'+table+'" VALUES (?)', ("qualification state",))
                before = hashlib.sha256(target.read_bytes()).hexdigest()
                with self.assertRaisesRegex(ValueError, "production_must_not_import_pre_t0_corpus"):
                    fresh_database(target, (table,))
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), before)

    def test_any_populated_tencent_table_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/"registry.db"
            with sqlite3.connect(target) as db:
                db.execute('CREATE TABLE "unexpected_skill_table" (body TEXT)')
                db.execute('INSERT INTO "unexpected_skill_table" VALUES (?)', ("old resource",))
            with self.assertRaises(ValueError):
                fresh_database(target, None)

    def test_empty_new_canonical_state_passes_without_modification(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/"state.db"
            with sqlite3.connect(target) as db:
                db.execute('CREATE TABLE evidence (id TEXT)')
            before = hashlib.sha256(target.read_bytes()).hexdigest()
            fresh_database(target, ("evidence", "sessions", "admission"))
            self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), before)
            fresh_database(Path(directory)/"not-created.db", ("evidence",))
            self.assertFalse((Path(directory)/"not-created.db").exists())


if __name__ == "__main__":
    unittest.main()
