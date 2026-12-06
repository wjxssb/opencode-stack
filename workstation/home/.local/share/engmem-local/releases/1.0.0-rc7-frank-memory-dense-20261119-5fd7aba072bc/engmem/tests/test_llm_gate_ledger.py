"""Ledger budget semantics: settled usage, bounded hold of unsettled reservations.

Regression target (incident 2026-10-26/27): reservations whose remote outcome
was never determined (state 'unknown' after an ambiguous transport failure)
deducted from every future day's budget forever. 107 rows held 9.6M of a 10M
daily budget and every retain call was rejected with
daily_memory_token_budget_exhausted. The hold is now bounded by
unknown_hold_days; aged-out rows stop deducting without being rewritten.
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engmem import llmgate


def utc_day(offset_days=0):
    return (datetime.now(timezone.utc) - timedelta(days=offset_days)).strftime('%Y-%m-%d')


class LedgerHoldWindowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / 'llm-gate-ledger.jsonl'
        self.ledger = llmgate.Ledger(self.path, 1_000_000)

    def tearDown(self):
        self._tmp.cleanup()

    def _reserve(self, tokens):
        ident = self.ledger.reserve(tokens)
        self.assertIsNotNone(ident)
        return ident

    def _age(self, ident, days_ago):
        with sqlite3.connect(self.ledger.db_path) as db:
            db.execute('UPDATE reservation SET day=? WHERE id=?', (utc_day(days_ago), ident))

    def test_completed_today_charges_verified_tokens(self):
        ident = self._reserve(100_000)
        self.ledger.settle(ident, {'job': 't'}, verified_tokens=40_000)
        self.assertEqual(self.ledger.remaining(), 1_000_000 - 40_000)

    def test_unknown_today_is_held_in_full(self):
        ident = self._reserve(100_000)
        self.ledger.settle(ident, {'reason': 'transport_unknown'})
        self.assertEqual(self.ledger.remaining(), 1_000_000 - 100_000)

    def test_unknown_older_than_window_stops_deducting(self):
        ident = self._reserve(100_000)
        self.ledger.settle(ident, {'reason': 'transport_unknown'})
        self._age(ident, 3)
        self.assertEqual(self.ledger.remaining(), 1_000_000)

    def test_unknown_at_window_boundary_is_still_held(self):
        ident = self._reserve(100_000)
        self.ledger.settle(ident, {'reason': 'transport_unknown'})
        self._age(ident, 2)  # default unknown_hold_days == 2, cutoff inclusive
        self.assertEqual(self.ledger.remaining(), 1_000_000 - 100_000)

    def test_stale_reserved_row_also_releases(self):
        ident = self._reserve(100_000)  # never settled (crashed worker)
        self._age(ident, 5)
        self.assertEqual(self.ledger.remaining(), 1_000_000)

    def test_aged_out_row_is_not_rewritten(self):
        ident = self._reserve(100_000)
        self.ledger.settle(ident, {'reason': 'transport_unknown'})
        self._age(ident, 3)
        self.ledger.remaining()
        with sqlite3.connect(self.ledger.db_path) as db:
            state, charged, day = db.execute(
                'SELECT state, charged, day FROM reservation WHERE id=?', (ident,)).fetchone()
        self.assertEqual((state, charged), ('unknown', 100_000))
        self.assertEqual(day, utc_day(3))

    def test_reserve_rejected_when_today_truly_exhausted(self):
        ident = self._reserve(600_000)
        self.ledger.settle(ident, {'job': 't'}, verified_tokens=600_000)
        self.assertIsNone(self.ledger.reserve(600_000))
        self.assertIsNotNone(self.ledger.reserve(400_000))

    def test_settlement_stays_idempotent(self):
        ident = self._reserve(100_000)
        self.ledger.settle(ident, {'job': 't'}, verified_tokens=30_000)
        self.ledger.settle(ident, {'job': 't'}, verified_tokens=999_999)  # late duplicate is a no-op
        self.assertEqual(self.ledger.remaining(), 1_000_000 - 30_000)

    def test_hold_window_is_configurable(self):
        ledger = llmgate.Ledger(self.path.with_name('l2.jsonl'), 1_000_000, None, 0)
        ident = ledger.reserve(100_000)
        ledger.settle(ident, {'reason': 'transport_unknown'})
        with sqlite3.connect(ledger.db_path) as db:
            db.execute('UPDATE reservation SET day=? WHERE id=?', (utc_day(1), ident))
        self.assertEqual(ledger.remaining(), 1_000_000)

    def test_invalid_hold_window_rejected(self):
        for bad in (-1, 31, True, '2', 2.0):
            with self.assertRaises(ValueError):
                llmgate.Ledger(self.path.with_name('l3.jsonl'), 1_000_000, None, bad)

    def test_unlimited_budget_never_rejects(self):
        ledger = llmgate.Ledger(self.path.with_name('l4.jsonl'), None)
        # Spend far past what any finite budget would allow; every reserve must succeed.
        for _ in range(5):
            ident = ledger.reserve(500_000)
            self.assertIsNotNone(ident)
            ledger.settle(ident, {'job': 't'}, verified_tokens=500_000)
        self.assertGreater(ledger.remaining(), llmgate.Ledger.UNLIMITED - 10**7)
        ident = ledger.reserve(500_000)
        self.assertIsNotNone(ident)
        ledger.settle(ident, {'reason': 'transport_unknown'})  # accounting still settles
        with sqlite3.connect(ledger.db_path) as db:
            states = dict(db.execute('SELECT state, COUNT(*) FROM reservation GROUP BY state').fetchall())
        self.assertEqual(states.get('completed'), 5)
        self.assertEqual(states.get('unknown'), 1)

    def test_unlimited_reports_positive_remaining_for_status_consumers(self):
        ledger = llmgate.Ledger(self.path.with_name('l5.jsonl'), None)
        ident = ledger.reserve(100_000)
        ledger.settle(ident, {'job': 't'}, verified_tokens=100_000)
        self.assertIsInstance(ledger.remaining(), int)
        self.assertGreater(ledger.remaining(), 0)  # deliver treats <=0 as defer

    def test_invalid_budget_still_rejected(self):
        for bad in (0, -5, True, '1000', 1000.0):
            with self.assertRaises(ValueError):
                llmgate.Ledger(self.path.with_name('l6.jsonl'), bad)

    def test_limited_budget_still_enforces(self):
        ledger = llmgate.Ledger(self.path.with_name('l7.jsonl'), 200_000)
        ident = ledger.reserve(150_000)
        ledger.settle(ident, {'job': 't'}, verified_tokens=150_000)
        self.assertIsNone(ledger.reserve(150_000))


if __name__ == '__main__':
    unittest.main()
