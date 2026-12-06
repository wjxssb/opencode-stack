"""Faults between the owner and the store, injected on the real capture cycle with a scratch store and a fake owner.

What must hold (2026-11-12 capture-gap audit): what was committed stays; what was not is read again or stands as a
gap row; reading the same journal again stores nothing twice; nothing goes missing without a row; what cannot be
captured is an open gap row with its code; meeting that gap again adds no row. The delivery half (a retain whose
answer was lost, an engine restart mid-write, a write that timed out, a worker that died) has its own suites:
test_delivery_unknown_release, _unknown_replay, _crash_requeue, _redrive, _owner_defer.
"""
import unittest
from unittest.mock import patch

from engmem.capture import Capture
from engmem.privacy import Redactor
from engmem.sources.owner import OwnerExportError
from engmem.tests import test_capture_scheduling as scheduling

# What the remote reader raises when the owner is gone, restarting, overloaded or slow, and what a socket raises itself.
FAULTS = (OwnerExportError('remote_owner_http_502'), OwnerExportError('remote_owner_http_503'),
          OwnerExportError('remote_owner_unavailable'), OwnerExportError('remote_owner_read_deadline'),
          TimeoutError('read timed out'), ConnectionResetError('link down'))


class CaptureFaults(unittest.TestCase):
    def setUp(self):
        self.base = scheduling.CaptureScheduling()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.cap, self.store, self.reader = self.base.cap, self.base.store, self.base.reader
        self.root, self.scope = self.base.root, self.base.scope
        self.base.remote(budget=0)
        self.old = [f'ses_old_{n}' for n in range(5)]

    def owner_messages(self, sid):
        return {m['message_id'] for m in self.reader.values[sid]['mutations'] if m['row']['type'] == 'user'}

    def stored(self, sid):
        """message id -> evidence rows naming it."""
        out = {}
        for (ref,) in self.store.q("SELECT source_record_id FROM evidence WHERE session_id=? AND source_record_id LIKE 'msg_%'", (sid,)):
            out[ref.split(':')[0]] = out.get(ref.split(':')[0], 0) + 1
        return out

    def picture(self):
        """Everything a fault must not change behind capture's back."""
        return {
            'evidence': self.store.q("SELECT count(*) FROM evidence")[0][0],
            'episodes': sorted(tuple(row) for row in self.store.q("SELECT session_id,status,count(*) FROM episodes GROUP BY 1,2")),
            'deliveries': sorted(tuple(row) for row in self.store.q("SELECT lane,action,count(*) FROM deliveries GROUP BY 1,2")),
            'admission': sorted((row[0], row[1], row[2]) for row in self.store.q("SELECT session_id,state,owner_revision FROM admission")),
            'gaps': self.store.q("SELECT count(*) FROM gaps")[0][0],
        }

    def assert_complete(self, sessions):
        for sid in sessions:
            self.assertEqual(self.store.admission(sid)['state'], 'CURRENT', sid)
            stored = self.stored(sid)
            self.assertEqual(self.owner_messages(sid) - set(stored), set(), sid + ': an owner message is not in the store')
            self.assertEqual({ref: n for ref, n in stored.items() if n > 1}, {}, sid + ': a message is stored twice')

    def change(self, sessions, text='changed'):
        for sid in sessions:
            self.base.add_mutation(sid, 'user', {'text': text + ' ' + sid})
            self.base.add_mutation(sid, 'idle', {'outcome': 'success'})

    def failing_after(self, good, fault):
        """The owner answers `good` snapshots, then every read fails."""
        real, seen = self.reader.snapshot, []
        def snapshot(sid, *args, **kwargs):
            seen.append(sid)
            if len(seen) > good:
                raise fault
            return real(sid, *args, **kwargs)
        self.reader.snapshot = snapshot
        return lambda: setattr(self.reader, 'snapshot', real)

    def test_an_owner_that_stops_answering_mid_pass_loses_nothing_and_withdraws_nothing(self):
        for fault in FAULTS:
            with self.subTest(fault=str(fault)):
                self.change(self.old)
                before = self.picture()
                restore = self.failing_after(2, fault)
                result = self.cap.cycle()
                restore()
                after = self.picture()
                self.assertTrue(result['errors'], 'the fault is reported')
                self.assertEqual(after['gaps'], before['gaps'], 'an unfinished read is not a gap')
                self.assertEqual([d for d in after['deliveries'] if d[1] == 'delete'], [d for d in before['deliveries'] if d[1] == 'delete'])
                self.assertEqual({row[1] for row in after['admission']}, {'CURRENT'})
                self.assertGreaterEqual(after['evidence'], before['evidence'])
                for _ in range(4):  # the owner is back: transient holds end with the next change or wait
                    self.cap._owner_transient.clear()
                    self.cap.cycle()
                self.assert_complete(self.old)

    def test_the_same_journal_read_again_stores_nothing_twice(self):
        self.change(self.old)
        self.cap.cycle()
        self.assert_complete(self.old)
        before = self.picture()
        # A consumer that lost its place: the stream cursors and the coordinator's commits are gone, the evidence is not.
        with self.store.tx() as db:
            db.execute("DELETE FROM streams WHERE stream_id LIKE 'owner:%'")
        for name in ('_commits', '_admitted', '_settled_denials', '_memo'):
            value = self.cap.coordinator.__dict__.get(name)
            if isinstance(value, dict):
                value.clear()
        self.reader.snapshots.clear()
        for _ in range(3):
            self.cap.cycle()
        after = self.picture()
        self.assertEqual(after['evidence'], before['evidence'])
        self.assertEqual(after['episodes'], before['episodes'])
        self.assertEqual([d for d in after['deliveries'] if d[1] == 'retain'], [d for d in before['deliveries'] if d[1] == 'retain'])
        self.assert_complete(self.old)

    def restarted(self):
        with patch('engmem.coordinator.configured_owner_reader', return_value=self.reader):
            return Capture(self.base.cfg, self.store, scheduling.API(self.reader, str(self.root)), Redactor(b'r' * 32))

    def test_a_restart_continues_from_the_store_and_captures_what_changed_while_it_was_down(self):
        self.change(self.old)
        restore = self.failing_after(2, OwnerExportError('remote_owner_http_502'))
        self.cap.cycle()  # killed here: two sessions committed, three not
        restore()
        committed = self.picture()
        self.change(['ses_old_4'], 'while down')
        second = self.restarted()
        second.cycle(); second.cycle()
        after = self.picture()
        self.assertGreater(after['evidence'], committed['evidence'])
        self.assert_complete(self.old)
        self.assertEqual(after['gaps'], committed['gaps'])
        again = self.picture()
        self.restarted().cycle()
        self.assertEqual(self.picture()['evidence'], again['evidence'], 'a second restart stores nothing new')

    def test_a_backlog_behind_a_flapping_owner_is_captured_in_full(self):
        many = [f'ses_many_{n}' for n in range(60)]
        for n, sid in enumerate(many):
            self.base.add_session(sid, updated=2000 + n)
            self.reader.values[sid]['session']['time_created'] = 1500
        real, count = self.reader.snapshot, [0]
        def snapshot(sid, *args, **kwargs):
            count[0] += 1
            if count[0] % 3 == 0:
                raise OwnerExportError('remote_owner_http_502')
            return real(sid, *args, **kwargs)
        self.reader.snapshot = snapshot
        cycles = 0
        while cycles < 40 and any((self.store.admission(sid) or {}).get('state') != 'CURRENT' for sid in many):
            self.cap._owner_transient.clear()
            self.cap.cycle(); cycles += 1
        self.reader.snapshot = real
        self.assertLess(cycles, 40, 'the backlog drains')
        self.assert_complete(many + self.old)
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps")[0][0], 0)
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], 0)

    def test_what_cannot_be_captured_is_one_open_row_with_its_code(self):
        sid = 'ses_old_2'
        self.base.unavailable.add(sid)
        self.change([sid])
        with self.assertLogs('engmem.capture', 'INFO') as logs:
            self.cap.cycle()
        self.assertEqual(self.store.admission(sid)['state'], 'GAP')
        rows = self.store.q("SELECT code,state,report_json FROM gaps WHERE stream_id=?", ('owner:' + sid,))
        self.assertEqual([(row[0], row[1]) for row in rows], [('owner_scope_unavailable', 'open')])
        self.assertEqual(len([line for line in logs.output if '"event": "capture_gap"' in line]), 1)
        self.assertGreater(self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], 0, 'the withdrawal is on the outbox')
        for n in range(5):  # met again: its backoff ended, or the session changed
            self.cap._scope_gaps.get(sid, {}).update(next_at=0)
            self.change([sid], f'again {n}')
            self.cap.cycle()
        self.assertEqual(self.store.q("SELECT count(*) FROM gaps WHERE stream_id=?", ('owner:' + sid,))[0][0], 1)
        # And it comes back by itself once the owner attests scope again; the row is then history, not open work.
        self.base.unavailable.discard(sid)
        self.change([sid], 'scope is back')
        self.cap._scope_gaps.get(sid, {}).update(next_at=0)
        self.cap.cycle(); self.cap._last_reconcile = 0.0; self.cap.cycle()
        self.assert_complete([sid])
        self.assertEqual([row[0] for row in self.store.q("SELECT state FROM gaps WHERE stream_id=?", ('owner:' + sid,))], ['resolved'])


if __name__ == '__main__':
    unittest.main()
