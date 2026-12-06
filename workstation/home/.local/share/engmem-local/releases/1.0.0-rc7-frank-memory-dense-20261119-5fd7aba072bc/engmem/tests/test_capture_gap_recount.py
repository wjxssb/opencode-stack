"""One capture gap is one row and one log line, however often capture meets it again.

2026-11-12: 1,529 `capture_gap` journal lines in 40 s after an OpenCode restart, against 16 in the eight hours before.
The same 1,529 sessions each time (1,527 created before the epoch's T0, two in a deleted scratch directory), twelve
times in three days: after every OpenCode restart and after most probe rounds. Each of those cycles began with a failed
session listing; the listing taken again during the pass (_notice_changes) then called every listed session new and
synced it, past the legacy rule and the scope-gap backoff that planning applies. Every sync read the owner, added a gap
row (the earlier one had been resolved as legacy_before_epoch / scope_directory_absent) and logged a line. In between,
sessions already fenced for an absent directory got a new row an hour, for the same reason: 85,000 rows by 11-12.
"""
import logging
import shutil
import unittest

from engmem.sources.opencode import ExportError
from engmem.sources.owner import OwnerExportError
from engmem.tests import test_capture_scheduling as scheduling

LEGACY = 40


class GapRecount(unittest.TestCase):
    def setUp(self):
        self.base = scheduling.CaptureScheduling()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.cap, self.store, self.reader = self.base.cap, self.base.store, self.base.reader
        self.root, self.scope = self.base.root, self.base.scope
        self.base.remote(budget=0)
        self.unavailable, self.scoped = self.base.unavailable, self.base.scoped
        for n in range(LEGACY):
            sid = f'ses_legacy_{n}'
            self.base.add_session(sid, updated=600 + n)
            self.reader.values[sid]['session']['time_created'] = 500
            self.unavailable.add(sid)
        self.cap.cycle()
        self.scoped.clear()

    def rows(self, state=None, prefix='ses_'):
        where = "stream_id LIKE ?" + (" AND state=?" if state else "")
        return self.store.q("SELECT count(*) FROM gaps WHERE " + where, ('owner:' + prefix + '%', *([state] if state else [])))[0][0]

    def blip(self):
        """A cycle as after an owner restart: its own listing fails, admitted sessions changed, the relist works."""
        for n in range(5):
            self.base.add_mutation(f'ses_old_{n}', 'user', {'text': 'changed'})
        real, calls = self.cap.api.sessions, []
        def sessions(**kw):
            calls.append(1)
            if len(calls) == 1:
                raise ExportError('http_status_502')
            return real(**kw)
        self.cap.api.sessions = sessions
        self.cap._listing_at -= 31
        self.cap.__dict__.pop('_relisted_at', None)
        with self.assertLogs('engmem.capture', 'INFO') as logs:
            result = self.cap.cycle()
            logging.getLogger('engmem.capture').info('marker')  # assertLogs needs one line
        self.cap.api.sessions = real
        self.assertEqual([e['source'] for e in result['errors']], ['owner_listing'])
        self.assertGreater(len(calls), 1, 'the pass listed again')
        return [line for line in logs.output if '"event": "capture_gap"' in line]

    def reconcile(self):
        self.cap._last_reconcile = 0.0
        self.cap.cycle()

    def test_settled_legacy_sessions_are_not_read_again_when_a_failed_listing_is_taken_again_mid_pass(self):
        self.assertEqual(self.cap.stats['legacy_settled'], LEGACY)
        self.assertEqual(self.rows(prefix='ses_legacy_'), 0)
        logged = self.blip()
        self.assertEqual([sid for sid in self.scoped if sid.startswith('ses_legacy_')], [])
        self.assertEqual(logged, [])
        self.assertEqual(self.rows(prefix='ses_legacy_'), 0)
        self.assertEqual({self.store.admission(f'ses_old_{n}')['state'] for n in range(5)}, {'CURRENT'})

    def test_a_legacy_session_first_seen_in_the_mid_pass_listing_is_settled_there(self):
        """Capture started while the owner was down: the first listing it ever gets is the one taken mid-pass."""
        self.cap._legacy_settled.clear()
        self.assertEqual(self.blip(), [])
        self.assertEqual(len(self.cap._legacy_settled), LEGACY)
        self.assertEqual([sid for sid in self.scoped if sid.startswith('ses_legacy_')], [])

    def test_repeated_owner_restarts_add_no_rows_and_no_lines(self):
        for _ in range(3):
            self.assertEqual(self.blip(), [])
            self.reconcile()
        self.assertEqual(self.rows(prefix='ses_legacy_'), 0)

    def test_a_session_waiting_out_its_scope_gap_backoff_is_not_read_again_either(self):
        self.base.add_session('ses_post_gap', updated=1600)
        self.reader.values['ses_post_gap']['session']['time_created'] = 1500
        self.unavailable.add('ses_post_gap')
        self.cap.cycle()
        self.assertEqual(self.rows('open', 'ses_post_gap'), 1)
        self.scoped.clear()
        self.assertEqual(self.blip(), [])
        self.assertNotIn('ses_post_gap', self.scoped)
        self.assertEqual(self.rows(prefix='ses_post_gap'), 1)

    def test_a_session_that_starts_while_the_listing_was_down_is_still_captured_in_that_pass(self):
        self.base.add_session('ses_new_during_blip', updated=3000)
        self.reader.values['ses_new_during_blip']['session']['time_created'] = 2900
        self.assertEqual(self.blip(), [])
        self.assertEqual(self.store.admission('ses_new_during_blip')['state'], 'CURRENT')

    def test_a_woken_legacy_session_is_not_read(self):
        woken = ['ses_legacy_3']
        self.cap._wake = type('Wake', (), {'drain': lambda self: [woken.pop()] if woken else []})()
        self.base.add_mutation('ses_old_0', 'user', {'text': 'changed'})
        self.cap.cycle()
        self.assertNotIn('ses_legacy_3', self.scoped)

    def absent_directory_session(self, sid, admitted):
        """A post-T0 session whose directory is gone. Admitted first when asked, so its GAP admission is bound."""
        gone = self.root / ('gone-' + sid)
        gone.mkdir()
        self.base.add_session(sid, updated=1600)
        self.reader.values[sid]['session']['time_created'] = 1500
        api_sessions = self.cap.api.sessions
        def sessions(**kw):
            out = api_sessions(**kw)
            for info in out:
                if info['id'] == sid:
                    info['location'] = {'directory': str(gone)}
            return out
        self.cap.api.sessions = sessions
        self.cap.cfg['capture'].update(native_owner_dynamic_scopes=True, full_resync_seconds=0)  # another directory is in scope; list in full
        if admitted:
            self.cap.cycle()
            self.assertEqual(self.store.admission(sid)['state'], 'CURRENT')
        shutil.rmtree(gone)
        self.unavailable.add(sid)
        self.reader.values[sid]['session']['time_updated'] += 1
        self.cap.cycle()
        return gone

    def reobserve(self, sid, times=3):
        """What the hourly backoff does: reconcile settles the row, the session's turn comes, the owner says the same."""
        lines = []
        for _ in range(times):
            self.reconcile()
            self.cap._scope_gaps[sid]['next_at'] = 0
            with self.assertLogs('engmem.capture', 'INFO') as logs:
                self.cap.cycle()
                logging.getLogger('engmem.capture').info('marker')  # assertLogs needs one line
            self.assertIn(sid, self.scoped, 'the session was read again')
            self.scoped.clear()
            lines += [line for line in logs.output if '"event": "capture_gap"' in line]
        return lines

    def test_a_never_admitted_session_in_an_absent_directory_is_one_gap_however_often_it_is_read_again(self):
        sid = 'ses_scratch_never'
        self.absent_directory_session(sid, admitted=False)
        self.assertEqual(self.rows(prefix=sid), 1)
        self.assertEqual(self.reobserve(sid), [])
        self.assertEqual(self.rows(prefix=sid), 1)
        self.assertEqual(self.rows('open', sid), 0)  # reconcile's verdict stands: nothing capture can act on
        self.assertIsNone(self.store.admission(sid))

    def test_a_fenced_session_in_an_absent_directory_is_one_gap_however_often_it_is_read_again(self):
        sid = 'ses_scratch_admitted'
        self.absent_directory_session(sid, admitted=True)
        self.assertEqual(self.store.admission(sid)['state'], 'GAP')
        self.assertEqual(self.rows(prefix=sid), 1)
        deletes = self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0]
        self.assertEqual(self.reobserve(sid), [])
        self.assertEqual(self.rows(prefix=sid), 1)
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0], deletes)

    def test_the_gap_is_recorded_again_once_the_reason_it_was_settled_for_no_longer_holds(self):
        sid = 'ses_scratch_back'
        gone = self.absent_directory_session(sid, admitted=False)
        self.reconcile()
        self.assertEqual(self.rows('open', sid), 0)
        gone.mkdir()  # the directory is back and the owner still attests no scope: open work again
        self.cap._scope_gaps[sid]['next_at'] = 0
        with self.assertLogs('engmem.capture', 'INFO') as logs:
            self.cap.cycle()
            logging.getLogger('engmem.capture').info('marker')
        self.assertEqual(len([line for line in logs.output if '"event": "capture_gap"' in line]), 1)
        self.assertEqual(self.rows('open', sid), 1)
        self.assertEqual(self.rows(prefix=sid), 2)


if __name__ == '__main__':
    unittest.main()
