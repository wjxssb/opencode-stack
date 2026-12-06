"""A message written with memory in front of it stays linked to what it saw, so deleting a source reaches the message.

Both ways in broke quietly. Automatic frames: Core's memorySources reads a typed frame with an array of sources, and since
the 2026-10-30 compact frame carries neither, runtime_inputs fell from about 95% of assistant messages to none. Manual recall:
Core appends "Operation feedback: ..." after the tool's JSON (2026-10-25), and the parse refused the whole result."""
import contextlib
import copy
import io
import json
import unittest

from engmem.episodes import short
from engmem.frame_lineage import MEMORY_FRAME_ENTRY, frame_revision_sources, frame_sources
from engmem.lineage_backfill import run as backfill
from engmem.store import digest
from engmem.tests import test_coordinator as T

SID = 'ses_test'


def compact(*ids, **extra):
    return {'status': 'available', 'relevant_history': {'ep_1': {'session': 'ses_other', 'lines': [{'id': i, 'text': 'old'} for i in ids]}}, **extra}


def appended(*values, anchor='msg:a'):
    return {'before_sha256': 'x', 'after_sha256': 'y',
            'appended_runtime': [[anchor, 'frame text', [['trace\0state', {'id': 'not-memory'}], *([MEMORY_FRAME_ENTRY, v] for v in values)]]]}


class Sources(unittest.TestCase):
    FULL = 'ev_' + 'a' * 64

    def test_every_place_a_compact_frame_states_a_source(self):
        frame = {'current_facts': {'b' * 12: {'status': 'open'}, 'c' * 12 + '+' + 'd' * 12: {'source_ids': ['c' * 12, 'd' * 12]}},
                 'relevant_history': {'ep_1': {'lines': [{'id': self.FULL}, {'id': 'e' * 12}], 'source_ids': ['f' * 12]}},
                 'verified_procedures': {'sop': {'source_ids': ['1' * 12]}}, 'sources': {'2' * 12: {'class': 'TOOL_RESULT'}}}
        self.assertEqual(frame_sources(frame), {self.FULL, *(x * 12 for x in 'bcdef12')})

    def test_only_structure_counts_never_text(self):
        frame = compact(self.FULL, title='see ' + 'b' * 12)
        frame['relevant_history']['ep_1']['lines'][0]['text'] = 'ev_' + 'c' * 64
        frame['warnings'] = ['ev_' + 'd' * 64]
        self.assertEqual(frame_sources(frame), {self.FULL})

    def test_a_key_that_is_no_source_id_is_ignored(self):
        self.assertEqual(frame_sources({'current_facts': {'#0': {}, 'sop1': {}}, 'relevant_history': {'ep_' + 'a' * 32: {'lines': []}}}), set())

    def test_a_typed_frame_stays_core_s_to_read(self):
        self.assertEqual(frame_sources({'type': 'ENGINEERING_MEMORY', 'sources': [{'id': self.FULL}]}), set())

    def test_a_journal_entry_states_frames_by_append_or_whole_value(self):
        self.assertEqual(frame_revision_sources(appended(compact(self.FULL))), {self.FULL})
        whole = {'value': {'version': 1, 'runtime': appended(compact(self.FULL))['appended_runtime'], 'data': []}}
        self.assertEqual(frame_revision_sources(whole), {self.FULL})
        for nothing in (None, {}, {'before_sha256': 'x', 'after_sha256': 'x'}, {'appended_runtime': 'bad'}, {'appended_runtime': [['a', 't', 'bad']]}):
            self.assertEqual(frame_revision_sources(nothing), set())


class Reader(T.Reader):
    """As the owner reader: journal entries, some carrying the session's runtime frames."""
    frames = ()

    def snapshot(self, sid, consumer=None):
        result = super().snapshot(sid, consumer)
        if consumer is not None and sid == SID:
            for revision, frame in self.frames:
                if revision > consumer.after(sid):
                    consumer.entry(sid, {'revision': revision, 'frame_revision': frame})
        return result


class Fixture:
    setUp_base, add, sync = T.CoordinatorBoundary.setUp, T.CoordinatorBoundary.add, T.CoordinatorBoundary.sync

    def setUp(self):
        self.setUp_base()
        self.reader = self.coordinator.reader = Reader(self.snap)

    def source(self):
        self.add('msg_source', 'user', {'text': 'Canonical port observation'}, 1)
        self.sync()
        return self.store.session_records(SID)[0]

    def reply(self, mid, rev):
        return self.add(mid, 'assistant', {'content': [{'type': 'text', 'text': 'Port is as recalled'}]}, rev)

    def record(self, mid):
        return next(r for r in self.store.session_records(SID) if r['message_id'] == mid)

    def recall_message(self, mid, rev, source, trailer='\nOperation feedback: PARTIAL; partial. Tool reported partial.'):
        frame = {'type': 'ENGINEERING_MEMORY', 'version': 1, 'status': 'partial', 'scope': self.scope.as_dict(),
                 'binding': {'session_id': SID, 'trust_epoch_id': self.receipt['epoch_id'], 'admission_state': 'CURRENT', 'privacy_policy': 'engmem-privacy/2'},
                 'sources': [{'id': source['evidence_id'], 'source_hash': source['source_hash'], 'scope': self.scope.as_dict()}]}
        return self.add(mid, 'assistant', {'content': [{'type': 'tool', 'id': 'call_' + mid, 'name': 'engineering_memory_recall',
            'state': {'status': 'completed', 'input': {'query': 'q'}, 'metadata': {'memory_origin': True},
                      'content': [{'type': 'text', 'text': json.dumps(frame) + trailer}]}}]}, rev)


class AutomaticFrames(Fixture, unittest.TestCase):
    def linked(self, cited):
        source = self.source()
        self.reader.frames = [(2, appended(compact(cited(source))))]
        self.reply('msg_reply', 3)
        self.sync()
        reply = self.record('msg_reply')
        self.assertEqual(reply['lineage']['runtime_inputs'], [source['evidence_id']])
        self.assertTrue(reply['memory_origin'])
        self.assertIn(source['evidence_id'], reply['derived_from'])
        return source, reply

    def test_a_message_after_a_frame_citing_a_short_id_is_linked(self):
        self.linked(lambda s: short(s['evidence_id']))

    def test_a_message_after_a_frame_citing_a_full_id_is_linked(self):
        self.linked(lambda s: s['evidence_id'])

    def test_deleting_the_source_reaches_the_message_and_its_episode(self):
        source, reply = self.linked(lambda s: short(s['evidence_id']))
        self.add('msg_idle', 'idle', {'outcome': 'success'}, 4)
        self.sync()
        eid = self.store.q('SELECT episode_id FROM episodes')[0][0]
        with self.store.tx() as db:
            self.store.add_tombstone(db, source['evidence_id'], None, 'canonical source deleted')
        self.assertIn(reply['evidence_id'], self.store.tombstoned([reply['evidence_id']]))
        self.assertEqual(self.store.episode(eid)['status'], 'deleted')

    def test_a_message_before_the_frame_is_not_linked(self):
        source = self.source()
        self.reply('msg_before', 2)
        self.reader.frames = [(3, appended(compact(short(source['evidence_id']))))]
        self.reply('msg_after', 4)
        self.sync()
        self.assertFalse(self.record('msg_before')['lineage'].get('runtime_inputs'))
        self.assertTrue(self.record('msg_after')['lineage'].get('runtime_inputs'))

    def test_a_user_message_is_not_memory_derived_by_a_frame(self):
        source = self.source()
        self.reader.frames = [(2, appended(compact(short(source['evidence_id']))))]
        self.add('msg_user2', 'user', {'text': 'A new statement'}, 3)
        self.sync()
        record = self.record('msg_user2')
        self.assertFalse(record['lineage'].get('runtime_inputs'))
        self.assertTrue(record['independent'])

    def test_the_link_survives_later_syncs_and_a_removed_frame(self):
        source = self.source()
        self.reader.frames = [(2, appended(compact(short(source['evidence_id']))))]
        self.reply('msg_first', 3)
        self.sync()
        self.reader.frames = []
        self.reply('msg_second', 4)
        self.sync()
        self.assertEqual(self.record('msg_second')['lineage']['runtime_inputs'], [source['evidence_id']])

    def test_a_denied_sync_keeps_the_frames_it_saw(self):
        source = self.source()
        self.reader.frames = [(2, appended(compact(short(source['evidence_id']))))]
        self.reply('msg_later', 3)
        real = self.store.record_trusted
        calls = {'n': 0}
        def refuse_once(record):
            calls['n'] += 1
            return calls['n'] > 1 and real(record)
        self.store.record_trusted, keep = refuse_once, self.store.record_trusted
        self.assertFalse(self.sync()['allowed'])
        self.store.record_trusted = keep
        self.reader.frames = []
        self.reply('msg_after', 4)  # a settled denial is reused until the owner moves
        self.assertEqual(self.sync()['state'], 'CURRENT')
        self.assertEqual(self.record('msg_later')['lineage']['runtime_inputs'], [source['evidence_id']])

    def test_a_short_id_naming_nothing_adds_nothing(self):
        self.source()
        self.reader.frames = [(2, appended(compact('0' * 12)))]
        self.reply('msg_reply', 3)
        self.sync()
        self.assertFalse(self.record('msg_reply')['lineage'].get('runtime_inputs'))


class ManualRecall(Fixture, unittest.TestCase):
    def test_core_s_trailing_feedback_does_not_cost_the_lineage(self):
        source = self.source()
        self.recall_message('msg_manual', 2, source)
        self.reply('msg_repeat', 3)
        self.sync()
        self.assertEqual(self.record('msg_repeat')['lineage']['runtime_inputs'], [source['evidence_id']])
        recalled = next(r for r in self.store.session_records(SID) if r['event_type'] == 'memory_recall')
        self.assertIn(source['evidence_id'], recalled['derived_from'])

    def test_prose_still_creates_no_reference(self):
        for text in ('ev_' + 'a' * 64, 'see {"type":"ENGINEERING_MEMORY"}', '[]', ''):
            raw = {'event_type': 'memory_recall', 'tool_name': 'engineering_memory_recall', 'content': text}
            self.assertEqual(self.coordinator._manual_recall_inputs(raw, SID, self.scope), [])


class Backfill(Fixture, unittest.TestCase):
    """Written while both paths were broken: edges only, records are immutable."""

    def written_unlinked(self):
        source = self.source()
        self.reply('msg_reply', 3)
        self.sync()
        self.assertFalse(self.record('msg_reply')['lineage'].get('runtime_inputs'))
        # The frame was in the journal all along.
        self.reader.frames = [(2, appended(compact(short(source['evidence_id']))))]
        return source, self.record('msg_reply')

    def run_backfill(self, **kw):
        return backfill(self.cfg, store=self.store, reader=self.reader, since='1970-01-01T00:00:00+00:00', pause=0, **kw)

    def edges(self, reply):
        return self.store.q("SELECT parent_ref FROM lineage WHERE child_ref=? AND kind='runtime_input'", (reply['evidence_id'],))

    def test_the_dry_run_finds_the_edge_and_writes_nothing(self):
        source, reply = self.written_unlinked()
        report = self.run_backfill()
        self.assertEqual((report['mode'], report['would_add'], report['added']), ('DRY_RUN_READ_ONLY', 1, 0))
        self.assertEqual(report['would_cascade'], 0)
        self.assertEqual(self.edges(reply), [])

    def test_apply_adds_it_once_and_a_later_deletion_reaches_the_message(self):
        source, reply = self.written_unlinked()
        self.assertEqual(self.run_backfill(apply=True)['added'], 1)
        self.assertEqual([tuple(r) for r in self.edges(reply)], [(source['evidence_id'],)])
        self.assertEqual(self.run_backfill(apply=True)['would_add'], 0)
        with self.store.tx() as db:
            self.store.add_tombstone(db, source['evidence_id'], None, 'deleted')
        self.assertIn(reply['evidence_id'], self.store.tombstoned([reply['evidence_id']]))

    def test_a_source_deleted_already_reaches_the_message_when_repaired(self):
        source, reply = self.written_unlinked()
        with self.store.tx() as db:
            self.store.add_tombstone(db, source['evidence_id'], None, 'deleted')
        self.assertEqual(self.store.tombstoned([reply['evidence_id']]), set())
        report = self.run_backfill()
        self.assertEqual(report['would_cascade'], 1)
        self.assertEqual(self.store.tombstoned([reply['evidence_id']]), set())
        self.run_backfill(apply=True)
        self.assertEqual(self.store.tombstoned([reply['evidence_id']]), {reply['evidence_id']})

    def test_a_manual_recall_is_repaired_from_its_stored_result(self):
        source = self.source()
        self.recall_message('msg_manual', 2, source)
        self.reply('msg_repeat', 3)
        keep = self.coordinator._manual_recall_inputs
        self.coordinator._manual_recall_inputs = lambda *a: []
        self.sync()
        self.coordinator._manual_recall_inputs = keep
        reply = self.record('msg_repeat')
        self.assertEqual(self.edges(reply), [])
        report = self.run_backfill(apply=True)
        self.assertGreaterEqual(report['added'], 1)
        self.assertEqual([tuple(r) for r in self.edges(reply)], [(source['evidence_id'],)])

    def test_a_session_the_owner_will_not_read_is_reported_and_skipped(self):
        self.written_unlinked()
        def refused(*a, **k):
            raise ValueError('remote_owner_scope_unavailable')
        self.reader.snapshot = refused
        report = self.run_backfill(apply=True)
        self.assertEqual(report['added'], 0)
        self.assertIn(SID, report['sessions_unreadable'])

    def test_a_run_out_of_time_says_so_and_the_next_continues(self):
        from engmem import cli
        from unittest.mock import patch
        self.written_unlinked()
        path = self.root / 'config.json'
        path.write_text(json.dumps({'state_dir': str(self.root), 'trusted_memory_epoch': self.receipt}))
        out = self.root / 'partial.json'
        command = ['--config', str(path), 'lineage-backfill', '--out', str(out), '--pause', '0', '--since', '1970-01-01T00:00:00+00:00']
        with contextlib.redirect_stdout(io.StringIO()), patch('engmem.lineage_backfill.configured_owner_reader', return_value=self.reader):
            cli.main([*command, '--seconds', '0'])
            first = json.loads(out.read_text())
            self.assertEqual((first['status'], first['sessions_done']), ('PARTIAL', []))
            cli.main(command)
            second = json.loads(out.read_text())
            self.assertEqual((second['status'], second['sessions_done'], second['would_add']), ('COMPLETE', [SID], 1))
            # Finished: nothing is read again, and nothing is counted twice.
            reads = []
            real = self.reader.snapshot
            self.reader.snapshot = lambda *a, **k: (reads.append(a), real(*a, **k))[1]
            cli.main(command)
            self.assertEqual(reads, [])
            self.assertEqual(json.loads(out.read_text())['would_add'], 1)

    def test_the_command_defaults_to_the_dry_run(self):
        from engmem import cli
        from unittest.mock import patch
        source, reply = self.written_unlinked()
        path = self.root / 'config.json'
        path.write_text(json.dumps({'state_dir': str(self.root), 'trusted_memory_epoch': self.receipt}))
        out = self.root / 'report.json'
        with contextlib.redirect_stdout(io.StringIO()), patch('engmem.lineage_backfill.configured_owner_reader', return_value=self.reader):
            cli.main(['--config', str(path), 'lineage-backfill', '--out', str(out), '--pause', '0', '--since', '1970-01-01T00:00:00+00:00'])
        self.assertEqual(json.loads(out.read_text())['would_add'], 1)
        self.assertEqual(self.edges(reply), [])


if __name__ == '__main__':
    unittest.main()
