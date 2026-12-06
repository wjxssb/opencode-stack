"""An owner refusal that is a fact about the session is a gap under backoff; a repeated transient refusal backs off.

Measured 2026-10-30: Core refuses one idle child session's material with its fixed 32 MiB per-session budget as
HTTP 503 {"_tag":"ServiceUnavailableError","message":"owner_material_byte_budget"}. The reader kept only the status
(remote_owner_http_503, OWNER_UNREACHABLE), so capture kept the admission and re-read the session every cycle: ~30k
refusals a day for six days, ~57% of capture's journal.
"""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import unittest

from engmem.coordinator import EXPORT_GAP_REASONS, OwnerUnreachable, export_fact
from engmem.sources.owner import OwnerExportError
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_capture_scheduling as scheduling
from engmem.tests.test_remote_owner import identity


class RefusalBody(unittest.TestCase):
    """Actual HTTP: the reader names the owner's budget refusal; every other refusal keeps its status code."""

    def setUp(self):
        self.owner, self.answer = identity(), (503, {'_tag': 'ServiceUnavailableError', 'message': 'owner_material_byte_budget',
                                                    'service': 'owner-material'})
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, value):
                raw = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status); self.send_header('Content-Length', str(len(raw))); self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.send(200, case.owner)

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send(*case.answer)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        self.reader = RemoteOwnerReader('http://127.0.0.1:' + str(self.server.server_port), 'fixture',
                                        expected_identity=copy.deepcopy(self.owner))

    def code(self):
        with self.assertRaises(OwnerExportError) as raised:
            self.reader.snapshot('ses_remote')
        return str(raised.exception)

    def test_the_owner_material_budget_is_named_and_is_a_gap_fact(self):
        self.assertEqual(self.code(), 'remote_owner_material_byte_budget')
        fact = export_fact(OwnerExportError(self.code()))
        self.assertEqual(EXPORT_GAP_REASONS[fact], 'owner_export_incomplete_byte_budget')

    def test_other_refusals_keep_the_status_alone(self):
        for answer in ((503, {'_tag': 'ServiceUnavailableError', 'message': 'owner_artifact_structure_invalid'}),
                       (503, {'message': 'quoted owner text ' + 'x' * 200}), (503, b'not json'), (503, b''),
                       (500, {'message': 'owner_material_byte_budget'}), (409, {'message': 'unknown_conflict'})):
            self.answer = answer
            self.assertEqual(self.code(), 'remote_owner_http_%d' % answer[0])
            self.assertIsNone(export_fact(OwnerExportError(self.code())))

    def test_exact_cursor_refusal_and_generation_races_have_distinct_codes(self):
        for message, expected in (
                ('owner_material_cursor_mismatch', 'remote_owner_cursor_refused'),
                ('owner_material_generation_changed', 'remote_owner_export_moved'),
                ('owner_material_item_changed', 'remote_owner_export_moved')):
            self.answer = (409, {'message': message})
            self.assertEqual(self.code(), expected)
            # A refused verified cursor is an integrity fact; a generation race
            # says nothing about session scope and must remain transient.
            self.assertEqual(export_fact(OwnerExportError(self.code())),
                             expected if expected == 'remote_owner_cursor_refused' else None)


def raising(codes):
    def scope_for(account, directory, sid):
        if sid in codes:
            raise OwnerExportError(codes[sid])
        return scope_for.scope
    return scope_for


class CaptureBackoff(unittest.TestCase):
    """The scheduling fixture (five CURRENT sessions) with a remote reader."""

    def setUp(self):
        self.base = scheduling.CaptureScheduling()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.cap, self.store, self.reader, self.cfg = self.base.cap, self.base.store, self.base.reader, self.base.cfg
        self.reader.remote = True
        self.codes = {}
        self.reader.scope_for = raising(self.codes)
        self.reader.scope_for.scope = self.base.scope

    def reads(self, sid, cycles):
        before = len(self.reader.snapshots)
        attempted = []
        original = self.reader.scope_for
        def counting(account, directory, s):
            if s == sid:
                attempted.append(s)
            return original(account, directory, s)
        self.reader.scope_for = counting
        try:
            for _ in range(cycles):
                self.cap.cycle()
        finally:
            self.reader.scope_for = original
        return len(attempted)

    def test_an_owner_budget_refusal_withdraws_to_a_gap_under_the_scope_gap_backoff(self):
        sid = 'ses_old_1'
        self.assertEqual(self.store.admission(sid)['state'], 'CURRENT')
        self.cfg['capture']['scope_gap_backoff'] = {'initial_s': 60, 'max_s': 240}
        self.codes[sid] = 'remote_owner_material_byte_budget'
        self.base.add_mutation(sid, 'user', {'text': 'a change the probe sees'})
        first = self.cap.cycle()
        self.assertEqual(first['sessions'].get('GAP'), 1)
        admission = self.store.admission(sid)
        self.assertEqual((admission['state'], admission['reason']), ('GAP', 'owner_export_incomplete_byte_budget'))
        gap = self.cap._scope_gaps[sid]
        self.assertEqual((gap['state'], gap['failures']), ('DEFERRED_SCOPE_GAP', 1))
        self.assertAlmostEqual(gap['next_at'] - time.time(), 60, delta=5)
        # Unchanged and within the backoff: not read again (it was read every cycle before).
        self.assertEqual(self.reads(sid, 10), 0)
        self.assertEqual(self.cap.stats['last_scheduled'].get('scope_gap_deferred'), 1)
        # The session changes: read at once; it fits the budget again and recovers.
        del self.codes[sid]
        self.reader.values[sid]['session']['time_updated'] += 1
        self.base.add_mutation(sid, 'user', {'text': 'smaller now'})
        self.cap.cycle()
        self.assertNotIn(sid, self.cap._scope_gaps)
        self.assertEqual(self.store.admission(sid)['state'], 'CURRENT')
        self.assertEqual({self.store.admission('ses_old_' + str(n))['state'] for n in (0, 2, 3, 4)}, {'CURRENT'})

    def test_a_repeated_identical_transient_refusal_backs_off_and_keeps_the_admission(self):
        sid = 'ses_old_2'
        self.cfg['capture']['owner_transient_backoff'] = {'after': 3, 'initial_s': 30, 'max_s': 120}
        self.codes[sid] = 'remote_owner_http_503'
        self.base.add_mutation(sid, 'user', {'text': 'a change the probe sees'})
        prior = self.store.admission(sid)
        self.assertEqual(self.reads(sid, 3), 3)
        held = self.cap._owner_transient[sid]
        self.assertEqual(held['repeats'], 3)
        self.assertAlmostEqual(held['next_at'] - time.time(), 30, delta=5)
        self.assertEqual(self.reads(sid, 10), 0)
        self.assertEqual(self.cap.stats['last_scheduled'].get('owner_transient_deferred'), 1)
        self.assertEqual(self.cap.stats['owner_transient_backoff'], 1)
        # Nothing was withdrawn: the prior admission stands (OwnerUnreachable).
        self.assertEqual(self.store.admission(sid)['state'], prior['state'])
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], 0)
        # The wait ends: read once more, still refused, the wait doubles (bounded by max_s).
        held['next_at'] = time.time() - 1
        self.assertEqual(self.reads(sid, 1), 1)
        self.assertAlmostEqual(self.cap._owner_transient[sid]['next_at'] - time.time(), 60, delta=5)
        for _ in range(4):
            self.cap._owner_transient[sid]['next_at'] = time.time() - 1
            self.cap.cycle()
        self.assertLessEqual(self.cap._owner_transient[sid]['next_at'] - time.time(), 121)
        # Another reason starts a new count; activity is read at once; a finished read clears the breaker.
        self.codes[sid] = 'remote_owner_http_502'
        self.reader.values[sid]['session']['time_updated'] += 1
        self.assertEqual(self.reads(sid, 1), 1)
        self.assertEqual((self.cap._owner_transient[sid]['reason'], self.cap._owner_transient[sid]['repeats']),
                         ('remote_owner_http_502', 1))
        del self.codes[sid]
        self.cap.cycle()
        self.assertNotIn(sid, self.cap._owner_transient)
        self.assertEqual(self.store.admission(sid)['state'], 'CURRENT')

    def test_an_owner_outage_of_a_few_cycles_defers_nothing(self):
        for n in range(5):
            self.codes['ses_old_' + str(n)] = 'remote_owner_http_502'
        for n in range(5):
            self.base.add_mutation('ses_old_' + str(n), 'user', {'text': 'a change the probe sees'})
        for _ in range(4):
            self.cap.cycle()
        self.assertFalse([h for h in self.cap._owner_transient.values() if h['next_at'] is not None])
        self.codes.clear()
        self.cap.cycle()
        self.assertEqual(self.cap._owner_transient, {})
        self.assertEqual({self.store.admission('ses_old_' + str(n))['state'] for n in range(5)}, {'CURRENT'})


if __name__ == '__main__':
    unittest.main()
