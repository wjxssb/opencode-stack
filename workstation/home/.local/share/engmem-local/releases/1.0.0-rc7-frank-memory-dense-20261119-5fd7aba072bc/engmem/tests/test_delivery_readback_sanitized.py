"""Readback accepts a document that is this delivery's text after Hindsight's own ingress strip (ASCII control
characters except tab, newline and carriage return; lone surrogates) under this delivery's payload hash, and nothing
looser. 2026-10-21: an episode quoting binary tool output carried NUL and 0x0f bytes; Hindsight stored the text
without them, the exact comparison called the completed retain superseded_or_mismatch, and the current episode stayed
quarantined (never reconciled) although its memory was stored. Real SQLite outbox; Hindsight answers are stubbed."""
import unittest

from engmem.tests import test_delivery_unknown_replay as replay

RAW = 'catalog … -> \x00Cached runtime\nlog unavailable\x00\x00\x0f\x00\x00 digest:T\ttab\r\nend\x7f'
STRIPPED = 'catalog … -> Cached runtime\nlog unavailable digest:T\ttab\r\nend'


class SanitizedReadback(unittest.TestCase):
    setUp = replay.DeliveryUnknownReplayTests.setUp
    claim = replay.DeliveryUnknownReplayTests.claim
    state = replay.DeliveryUnknownReplayTests.state

    def stored(self, text, payload_hash, operation='completed'):
        def request(method, path, *args, **kwargs):
            if '/operations/' in path:
                return 200, {'status': operation}
            return 200, {'id': 'fixture-document', 'original_text': text, 'memory_unit_count': 7,
                         'document_metadata': {'payload_hash': payload_hash}}
        self.backend.request.side_effect = request

    def test_text_stored_without_control_characters_is_this_delivery(self):
        d = self.claim()
        self.stored(STRIPPED, d['payload_hash'])
        rb = self.worker.readback('bank', 'op', d, RAW)
        self.assertEqual((rb['status'], rb['memory_unit_count']), ('completed', 7))

    def test_exact_text_is_still_this_delivery(self):
        d = self.claim()
        self.stored(RAW, d['payload_hash'])
        self.assertEqual(self.worker.readback('bank', 'op', d, RAW)['status'], 'completed')

    def test_another_payload_hash_is_still_a_mismatch(self):
        d = self.claim()
        self.stored(STRIPPED, 'f' * 64)
        self.assertEqual(self.worker.readback('bank', 'op', d, RAW)['status'], 'superseded_or_mismatch')

    def test_text_that_differs_beyond_the_strip_is_still_a_mismatch(self):
        d = self.claim()
        for other in (STRIPPED.replace('runtime', 'runtimes'), STRIPPED.replace('\t', ''), STRIPPED.replace('\r', ''),
                      STRIPPED + ' ', RAW.replace('\x00', ' ')):
            self.stored(other, d['payload_hash'])
            self.assertEqual(self.worker.readback('bank', 'op', d, RAW)['status'], 'superseded_or_mismatch', repr(other))

    def test_a_quarantined_false_mismatch_is_reconciled_as_delivered(self):
        d = self.claim()
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='quarantined', last_error='retain_superseded_or_mismatch', "
                       "dispatch_started_at=1, lease_token=NULL, body_json=json_set(body_json, '$.text', ?)", (RAW,))
        self.stored(STRIPPED, d['payload_hash'])
        self.worker.reconcile_quarantined()
        row = self.state(d)
        self.assertEqual(row['state'], 'acked')
        self.assertEqual(self.store.q("SELECT count(*) FROM reconciliations WHERE delivery_id=?", (d['delivery_id'],))[0][0], 1)

    def test_a_real_mismatch_stays_quarantined(self):
        d = self.claim()
        with self.store.tx() as db:
            db.execute("UPDATE deliveries SET state='quarantined', last_error='retain_superseded_or_mismatch', "
                       "dispatch_started_at=1, lease_token=NULL, body_json=json_set(body_json, '$.text', ?)", (RAW,))
        self.stored(STRIPPED, 'e' * 64)  # a newer revision's document
        self.worker.reconcile_quarantined()
        self.assertEqual(self.state(d)['state'], 'quarantined')


if __name__ == '__main__':
    unittest.main()
