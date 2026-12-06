"""Turn-start snapshot admission (2026-10-19): a recall reads memory committed before the current turn and never waits
for capture of the turn's own content; deletion, privacy, revision of history, gaps and broken chains still deny, also
while a recall is in flight.

The six qualification cases (user, 2026-10-19) run against a real store and real capture (Coordinator.sync), with an
owner that journals rows as the owner does (a revision links its before-image by hash; a deletion carries the row):
  1 first recall of a new session; 2 normal next turn; 3 right after a tool result; 4 that tool result recallable on
  the following turn; 5 delayed/failed capture; 6 deletion/privacy, also invalidating an in-flight recall.
"""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from engmem import config, epoch
from engmem import config as C
from engmem import coordinator
from engmem.admission import revision
from engmem.bridge import Bridge
from engmem.coordinator import Coordinator, owner_admission
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.store import Store, digest
from engmem import turn_start
from engmem.turn_start import Privacy

SID = 'ses_test'


def head(rev):
    return None if rev <= 0 else digest(['head', rev])


def text(value):
    return {'content': [{'type': 'text', 'text': value}], 'time': {'completed': 5000}}


def tool(status, output=None):
    state = {'status': status, 'input': {'command': 'pytest -q'}}
    if output is not None:
        state['content'] = [{'type': 'text', 'text': output}]
    return {'content': [{'type': 'tool', 'id': 'call_1', 'name': 'shell', 'state': state}]}


class Owner:
    """The owner reader: journal material after the consumer's cursor, each entry chained to the head before it and
    carrying its rows (sources.owner._deliver order: mutations, then the entry)."""
    def __init__(self, snap):
        self.value, self.reads = snap, 0

    def snapshot(self, sid, consumer=None):
        self.reads += 1
        result = copy.deepcopy(self.value)
        if consumer is not None:
            after = consumer.after(sid)
            for mutation in result.get('mutations') or []:
                rev = mutation['owner_proof']['journal_revision']
                if rev > after:
                    consumer.mutation(sid, mutation)
                    consumer.entry(sid, {'revision': rev, 'previous_sha256': head(rev - 1),
                                         'message_mutations': [{'row_json': json.dumps(mutation['row'])}]})
        return result

    def probe(self, ids):
        return digest([ids, self.value])


class Fold:
    """sources.owner._Fold's recent window: (revision, bytes, entry, mutations, recovered) records."""
    def __init__(self, records):
        self.records, self.revision = records, records[-1][0] if records else 0

    def window(self, after):
        if after >= self.revision:
            return []
        records = [record for record in self.records if record[0] > after]
        return records if records and records[0][0] == after + 1 else None


class FoldOwner(Owner):
    """An owner reader with a fold cache, as the bridge's: the summary snapshot, then the delta from the fold.
    ``keep`` bounds the recent window (None: every record)."""
    keep = None

    def _cached_fold(self, sid):
        records = [(m['owner_proof']['journal_revision'], 0,
                    {'revision': m['owner_proof']['journal_revision'], 'sha256': head(m['owner_proof']['journal_revision']),
                     'previous_sha256': head(m['owner_proof']['journal_revision'] - 1),
                     'message_mutations': [{'row_json': json.dumps(m['row'])}]}, [copy.deepcopy(m)], [])
                   for m in self.value['mutations']]
        return Fold(records[-self.keep:] if self.keep else records)


class Fixture(unittest.TestCase):
    OWNER = Owner

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.scope = resolve('test-account', self.root)
        self.cfg = config.load(self.root / 'none.json')
        self.cfg.update(account_id='test-account', state_dir=str(self.root))
        self.cfg['hindsight'].update(service_instance_id='attempt4-component-fresh', privacy_epoch=2)
        self.receipt = epoch.create(t0_unix_ms=1000, mode='QUALIFICATION', owner={'exe_sha256': 'a' * 64},
            memory_release={'source': 'component'}, privacy_policy='engmem-privacy/2', schema_version=3,
            capture_cursor_start={'event_seq': 0}, scope_policy={'scope': self.scope.as_dict()},
            hindsight_namespace='attempt4-component-fresh', sop_generation='test-sop', code_provider_generation='test-code')
        self.cfg['trusted_memory_epoch'] = self.receipt
        self.store = Store(self.root / 'store.db'); self.addCleanup(self.store.close)
        self.store.bind_privacy_namespace('attempt4-component-fresh', 2)
        self.snap = {'consistent': True, 'epoch': self.receipt, 'trust_state': 'TRUSTED_POST_T0',
            'scope_observation': {'status': 'ATTESTED', 'scope': self.scope.as_dict()}, 'ancestors': [], 'gaps': [],
            'session': {'id': SID, 'project_id': 'p', 'title': 'test', 'time_created': 1000, 'time_updated': 1100},
            'privacy_complete': True, 'privacy_inputs': [], 'mutations': [], 'message_rows': [],
            'watermark': {'journal_revision': 0, 'journal_head_sha256': None, 'projection_sha256': 'c' * 64,
                          'frames_sha256': 'd' * 64}}
        self.owner = self.OWNER(self.snap)
        self.coordinator = Coordinator(self.cfg, self.store, self.owner, Redactor(b'r' * 32))
        self.privacy = Privacy(Redactor(b'k' * 32))
        self.rev, self.rows = 0, {}

    def add(self, mid, kind, data=None, op='upsert'):
        """One owner journal entry: a new row, a revision of a row the journal holds, or the deletion of one."""
        self.rev += 1
        rev, prior = self.rev, self.rows.get(mid)
        if op == 'delete':
            row = prior
        else:
            seq = prior['seq'] if prior else 1 + max([r['seq'] for r in self.rows.values()], default=0)
            row = {'id': mid, 'session_id': SID, 'type': kind, 'seq': seq,
                   'time_created': prior['time_created'] if prior else 1000 + rev, 'time_updated': 1000 + rev,
                   'data': {'time': {'created': 1000 + rev}, **(data or {})}}
        sha = digest(row)
        proof = {'epoch_id': self.receipt['epoch_id'], 'source_hash': sha, 'observed_at_ms': 1000 + rev,
                 'journal_revision': rev, 'owner_event_seq': rev, 'event_id': 'event_' + str(rev),
                 'journal_head_sha256': head(rev), 'entry_sha256': digest(['entry', rev]),
                 'scope': self.scope.as_dict(), 'origin_status': 'TRUSTED_POST_T0'}
        mutation = {'op': op, 'message_id': mid, 'row': row, 'source_hash': sha, 'owner_proof': proof,
                    'trust_status': 'TRUSTED_POST_T0', 'derived_from': []}
        if prior is not None and op == 'upsert':
            mutation['prior_source_hash'] = digest(prior)
        self.snap['mutations'].append(mutation)
        self.snap['privacy_inputs'].append({'row_json': json.dumps(row)})
        if op == 'delete':
            self.rows.pop(mid)
        else:
            self.rows[mid] = row
        self.snap['message_rows'] = copy.deepcopy(list(self.rows.values()))
        self.snap['watermark'].update(journal_revision=rev, journal_head_sha256=head(rev))
        # As the owner does: every journal entry renews the time of the scope observation (part of the revision).
        self.snap['scope_observation']['observed_at'] = 1_792_000_000_000 + rev

    def turn(self, n, value):
        self.add(f'msg_user_{n}', 'user', {'text': value})

    def capture(self):
        return self.coordinator.sync(SID, str(self.root))

    def admit(self, **kw):
        return turn_start.admission(self.owner, self.store, self.privacy, SID, self.scope, self.receipt, **kw)

    def exact(self):
        return owner_admission(self.owner, self.store, SID, self.scope, self.receipt)

    def evidence(self):
        return self.store.q('SELECT count(*) FROM evidence')[0][0]

    def memory(self):
        return json.dumps(self.store.session_records(SID))


class TurnStartCases(Fixture):
    # A reader without a fold cache keeps the exact path for a child session; with one, ancestors appearing during a
    # recall change the owner identity the frame was admitted at (test_turn_start_lineage covers child sessions).
    ANCESTORS_APPEAR = 'turn_start_lineage_has_ancestors'

    def test_1_first_recall_of_a_new_session_does_not_wait_for_capture(self):
        self.turn(1, 'What did we decide about the retry budget last week?')
        self.assertEqual(self.exact()['state'], 'LAGGING')  # the old path waited here, then gave up
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual((result['snapshot'], result['as_of_journal_revision']), ('turn_start', 0))
        self.assertEqual(result['owner_revision'], revision({**self.snap, 'watermark': {'journal_revision': 0}}))
        self.assertRegex(result['owner_revision'], '^[a-f0-9]{64}$')  # the plugin's binding check
        self.assertEqual((result['delta']['user_messages'], result['behind_turns']), (1, 0))
        self.assertEqual(self.evidence(), 0)  # nothing of the current turn is memory yet

    def test_2_next_turn_recalls_what_capture_committed(self):
        self.turn(1, 'Remember the port 19357 for the dev server')
        self.add('msg_a1', 'assistant', text('Noted: port 19357.'))
        self.assertEqual(self.capture()['state'], 'CURRENT')
        committed, before = self.store.admission(SID)['owner_revision'], self.evidence()
        self.turn(2, 'Which port did I give you?')
        self.assertEqual(self.exact()['state'], 'LAGGING')
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual((result['owner_revision'], result['as_of_journal_revision']), (committed, 2))
        self.assertEqual((result['delta']['user_messages'], result['behind_turns']), (1, 0))
        self.assertEqual(self.evidence(), before)  # turn 1 is memory, turn 2 is not yet
        self.assertIn('19357', self.memory())
        self.assertNotIn('Which port', self.memory())

    def test_2b_next_turn_after_capture_committed_the_previous_turn_mid_way(self):
        # The turn open at the cursor completes after it (its tool result lands, the next user message follows).
        self.turn(1, 'Run the tests')
        self.add('msg_a1', 'assistant', tool('running'))
        self.capture()
        self.add('msg_a1', 'assistant', tool('completed', '12 passed in 0.41s'))
        self.add('msg_a2', 'assistant', text('All 12 tests pass.'))
        self.turn(2, 'Commit it')
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual((result['as_of_journal_revision'], result['delta']['revised'], result['behind_turns']), (2, 1, 0))

    def test_3_recall_right_after_a_tool_result_does_not_wait(self):
        # Capture committed mid-turn while the tool ran; the result revises the turn's own assistant message.
        self.turn(1, 'Run the tests')
        self.add('msg_a1', 'assistant', tool('running'))
        self.assertEqual(self.capture()['state'], 'CURRENT')
        self.add('msg_a1', 'assistant', tool('completed', '12 passed in 0.41s'))
        self.assertEqual(self.exact()['state'], 'LAGGING')
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual((result['delta']['user_messages'], result['delta']['revised'], result['behind_turns']), (0, 1, 0))
        # A tool result that is a new step (a new row) is a plain continuation as well.
        self.add('msg_a2', 'assistant', tool('completed', '3 failed'))
        self.assertTrue(self.admit()['allowed'])

    def test_4_the_tool_result_is_recallable_on_the_following_turn(self):
        self.turn(1, 'Run the tests')
        self.add('msg_a1', 'assistant', tool('running'))
        self.capture()
        self.add('msg_a1', 'assistant', tool('completed', '12 passed in 0.41s'))
        self.assertTrue(self.admit()['allowed'])
        self.assertNotIn('12 passed', self.memory())  # this turn: not memory yet (the model has it in context)
        self.assertEqual(self.capture()['state'], 'CURRENT')  # capture commits it after the turn
        self.turn(2, 'Did the tests pass?')
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual(result['as_of_journal_revision'], 3)
        self.assertIn('12 passed', self.memory())

    def test_5_delayed_or_failed_capture_keeps_the_committed_snapshot(self):
        self.turn(1, 'Remember the port 19357')
        self.add('msg_a1', 'assistant', text('Noted.'))
        self.capture()
        committed, before = self.store.admission(SID)['owner_revision'], self.evidence()
        self.turn(2, 'Change it to 19358')
        self.add('msg_a2', 'assistant', text('Changed to 19358.'))
        self.turn(3, 'Which port now?')
        with patch.object(self.store, 'set_admission', side_effect=RuntimeError('capture failed')):
            with self.assertRaises(RuntimeError):
                self.capture()
        result = self.admit()
        self.assertTrue(result['allowed'], result)
        self.assertEqual((result['owner_revision'], result['as_of_journal_revision']), (committed, 2))
        self.assertEqual(result['behind_turns'], 1)  # turn 2 is not memory yet, and the frame says so
        self.assertEqual(self.evidence(), before)  # nothing uncommitted is visible
        self.assertNotIn('19358', self.memory())

    def test_6a_a_deletion_after_the_cursor_denies(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, 'Forget that')
        self.add('msg_user_1', 'user', op='delete')
        self.assertEqual(self.admit()['reason'], 'turn_start_delta_not_append_only')

    def test_6b_privacy_after_the_cursor_denies(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, '/private my personal notes follow')
        result = self.admit()
        self.assertEqual((result['allowed'], result['state'], result['reason']),
                         (False, 'QUARANTINED', 'private_conversation_lineage'))

    def test_6b_session_privacy_outside_the_messages_denies(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, 'Which port?')
        self.assertTrue(self.admit()['allowed'])
        self.snap['privacy_inputs'].append({'before_session': {'metadata': {'privacy': 'private'}}})
        self.assertEqual(self.admit()['state'], 'QUARANTINED')

    def test_6c_a_revision_of_history_denies_but_the_current_turn_may_stream(self):
        self.turn(1, 'Remember the port 19357')
        self.add('msg_a1', 'assistant', text('Noted: 19357.'))
        self.turn(2, 'And the host?')
        self.add('msg_a2', 'assistant', text('Partial ans'))
        self.capture()
        self.add('msg_a2', 'assistant', text('Partial answer, now complete.'))  # the open turn completes: fine
        self.assertTrue(self.admit()['allowed'])
        self.add('msg_a1', 'assistant', text('Noted: 19358.'))  # turn 1 rewritten: its memory is invalid
        self.assertEqual(self.admit()['reason'], 'turn_start_history_revised')

    def test_6d_a_secret_in_the_current_turn_neither_blocks_recall_nor_reaches_memory(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        before = self.evidence()
        self.turn(2, 'use the key sk-ant-' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4')
        self.assertTrue(self.admit()['allowed'])
        self.assertEqual(self.evidence(), before)
        self.assertNotIn('A1b2C3d4', self.memory())

    def test_6e_an_invalidation_during_the_recall_withdraws_it(self):
        self.turn(1, 'Remember the port 19357')
        self.add('msg_a1', 'assistant', text('Noted.'))
        self.turn(2, 'And the host is deb')
        self.add('msg_a2', 'assistant', text('Noted too.'))
        self.capture()
        self.turn(3, 'Which port?')
        first = self.admit()
        self.assertTrue(first['allowed'])
        recheck = dict(cursor=first['cursor'], identity=first['identity'])
        self.assertTrue(self.admit(**recheck)['allowed'])  # unchanged: the frame stands
        # Capture committing meanwhile is progress, not invalidation.
        self.add('msg_a3', 'assistant', text('Port 19357.'))
        self.assertEqual(self.capture()['state'], 'CURRENT')
        self.assertTrue(self.admit(**recheck)['allowed'])
        parent = [{'session_id': 'ses_parent', 'gaps': [], 'watermark': {'journal_revision': 3},
                   'scope_observation': {'status': 'ATTESTED', 'scope': self.scope.as_dict()}}]
        proof = {'kind': 'owner_non_git_observation', 'owner_project_id': 'other'}
        for change, reason in [
                (lambda: self.add('msg_user_1', 'user', op='delete'), 'turn_start_delta_not_append_only'),
                (lambda: self.add('msg_a1', 'assistant', text('Revised.')), 'turn_start_history_revised'),
                (lambda: self.turn(4, '/private from here on'), 'private_conversation_lineage'),
                (lambda: self.snap.update(deleted=True), 'owner_session_deleted'),
                (lambda: self.snap['gaps'].append({'code': 'owner_capture_gap'}), 'owner_capture_gap'),
                (lambda: self.snap.update(ancestors=parent), self.ANCESTORS_APPEAR),
                (lambda: self.snap['scope_observation'].update(proof=proof), 'turn_start_owner_identity_changed')]:
            with self.subTest(reason=reason):
                saved = copy.deepcopy((self.snap, self.rev, self.rows))
                change()
                self.assertEqual(self.admit(**recheck)['reason'], reason)
                self.snap.clear(); self.snap.update(saved[0]); self.rev, self.rows = saved[1], saved[2]
                self.assertTrue(self.admit(**recheck)['allowed'])

    def test_6f_unsound_or_denied_sessions_are_never_admitted(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, 'Which port?')
        cursor = dict(self.store.stream('owner:' + SID)[0])
        identity = self.admit()['identity']
        broken = self.admit(cursor={**cursor, 'journal_head_sha256': 'f' * 64}, identity=identity)
        self.assertEqual(broken['reason'], 'turn_start_journal_chain_broken')
        self.snap['scope_observation'] = {'status': 'ATTESTED', 'scope': {**self.scope.as_dict(), 'branch': 'other'}}
        self.assertFalse(self.admit()['allowed'])
        self.snap['scope_observation'] = {'status': 'ATTESTED', 'scope': self.scope.as_dict()}
        self.snap['privacy_complete'] = False
        self.assertEqual(self.admit()['state'], 'GAP')
        self.snap['privacy_complete'] = True
        self.assertTrue(self.admit()['allowed'])
        with self.store.tx() as db:
            db.execute("UPDATE admission SET state='QUARANTINED', reason='private_conversation_lineage' WHERE session_id=?", (SID,))
        self.assertEqual(self.admit()['state'], 'QUARANTINED')

    def test_a_session_with_ancestors_keeps_the_exact_path(self):
        # Its lineage privacy spans the parent's journal, which the turn-start check does not replay.
        self.snap['ancestors'] = [{'session_id': 'ses_parent', 'gaps': [], 'trust_state': 'TRUSTED_POST_T0', 'deleted': False,
                                   'watermark': {'journal_revision': 3, 'journal_head_sha256': 'p' * 64},
                                   'scope_observation': {'status': 'ATTESTED', 'scope': self.scope.as_dict(), 'observed_at': 1}}]
        self.turn(1, 'Continue the parent task')
        self.assertEqual(self.capture()['state'], 'CURRENT')
        self.turn(2, 'Next step')
        self.assertEqual(self.admit()['reason'], 'turn_start_lineage_has_ancestors')

    def test_only_the_time_of_the_scope_observation_may_move(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, 'Which port?')
        first = self.admit()
        self.assertTrue(first['allowed'], first)
        recheck = dict(cursor=first['cursor'], identity=first['identity'])
        self.snap['scope_observation']['observed_at'] += 5000  # a later observation of the same scope
        self.assertTrue(self.admit(**recheck)['allowed'])
        self.snap['scope_observation']['proof'] = {'kind': 'owner_non_git_observation', 'owner_project_id': 'other'}
        self.assertEqual(self.admit(**recheck)['reason'], 'turn_start_owner_identity_changed')

    def test_a_new_private_session_is_denied_and_an_unreadable_owner_fails_closed(self):
        self.turn(1, '[private] about my health')
        self.assertEqual(self.admit()['state'], 'QUARANTINED')
        owner = Mock(); owner.snapshot.side_effect = OSError('link down')
        result = turn_start.admission(owner, self.store, self.privacy, SID, self.scope, self.receipt)
        self.assertEqual((result['allowed'], result['reason']), (False, 'turn_start_owner_unavailable'))

    def test_unchanged_history_is_judged_once(self):
        for n in range(1, 4):
            self.turn(n, f'message {n}')
        self.capture()
        self.turn(4, 'next')
        with patch.object(coordinator, 'privacy_of', wraps=coordinator.privacy_of) as judged:
            self.privacy = Privacy(Redactor(b'k' * 32))
            self.assertTrue(self.admit()['allowed'])
            first = judged.call_count
            self.assertTrue(self.admit()['allowed'])
            self.assertEqual(judged.call_count, first)  # the same bytes again: all from the memo


class TurnStartCasesFolded(TurnStartCases):
    """The same cases through the bridge's reader: one summary read, the delta from its fold cache."""
    OWNER = FoldOwner
    ANCESTORS_APPEAR = 'turn_start_owner_identity_changed'

    def test_a_session_with_ancestors_keeps_the_exact_path(self):
        # With a fold cache the parent's journal is judged from its own cursor (test_turn_start_lineage); this fake
        # fold holds no parent journal reaching the parent's head, so the parent check denies.
        self.snap['ancestors'] = [{'session_id': 'ses_parent', 'gaps': [], 'trust_state': 'TRUSTED_POST_T0', 'deleted': False,
                                   'watermark': {'journal_revision': 3, 'journal_head_sha256': 'p' * 64},
                                   'scope_observation': {'status': 'ATTESTED', 'scope': self.scope.as_dict(), 'observed_at': 1}}]
        self.turn(1, 'Continue the parent task')
        self.assertEqual(self.capture()['state'], 'CURRENT')
        self.turn(2, 'Next step')
        result = self.admit()
        self.assertFalse(result['allowed'])
        self.assertTrue(result['reason'].startswith('turn_start_ancestor_'), result)

    def test_a_cursor_beyond_the_recent_window_keeps_the_old_wait(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, 'Which port?')
        self.add('msg_a2', 'assistant', text('Looking.'))
        self.assertTrue(self.admit()['allowed'])
        self.owner.keep = 1  # the window holds only the newest entry: it no longer reaches the cursor
        self.assertEqual(self.admit()['reason'], 'turn_start_delta_not_cached')

    def test_the_summary_is_the_only_owner_read(self):
        self.turn(1, 'Remember the port 19357')
        self.capture()
        self.turn(2, 'Which port?')
        reads = self.owner.reads
        self.assertTrue(self.admit()['allowed'])
        self.assertEqual(self.owner.reads, reads + 1)


class BridgeWiring(unittest.TestCase):
    """Fake owner/router/clock, as BridgePrestartAndWake: the recall never sleeps on a turn-start admission, binds the
    committed revision, re-checks after retrieval, and keeps the old bounded wait otherwise."""
    def setUp(self):
        self.now = [0.0]; self.scope = resolve('component-account', '/tmp', git=False)
        self.bridge = Bridge.__new__(Bridge); self.bridge.cfg = C.load('/absent-component-config')
        self.bridge.cfg['retrieval']['auto_recall_directories'] = ['/tmp']
        self.bridge.refresh_config = lambda: None; self.bridge.api = Mock()
        self.bridge.api.session.return_value = {'location': {'directory': '/tmp'}}
        self.bridge.epoch = {'epoch_id': 'component-epoch', 'privacy_policy': 'engmem-privacy/2'}
        self.bridge.store = Mock(); self.bridge.store.admission.return_value = {'state': 'CURRENT'}
        self.bridge.router = Mock(); self.bridge.router.prestart_code.return_value = None
        self.bridge.router.frame.return_value = ({'status': 'available', 'sources': [], 'current_code_context': []}, {})
        self.body = {'session_id': 'ses_component', 'directory': '/tmp', 'query': 'which port did I give you', 'mode': 'auto'}
        self.lagging = {'allowed': False, 'state': 'LAGGING', 'reason': 'owner_revision_not_captured'}
        self.current = {'allowed': True, 'owner_revision': 'b' * 64, 'state': 'CURRENT'}
        self.admitted = {'allowed': True, 'state': 'CURRENT', 'reason': 'turn_start_snapshot', 'snapshot': 'turn_start',
                         'owner_revision': 'e' * 64, 'as_of_journal_revision': 7, 'owner_journal_revision': 9,
                         'delta': {'entries': 2, 'mutations': 2, 'user_messages': 1, 'revised': 0}, 'behind_turns': 0,
                         'cursor': {'journal_revision': 7}, 'identity': 'i' * 64}
        self.slept = []

    def call(self):
        def sleep(seconds):
            self.slept.append(seconds); self.now[0] += max(seconds, .025)
        with patch('engmem.bridge.time.monotonic', side_effect=lambda: self.now[0]), \
                patch('engmem.bridge.time.sleep', side_effect=sleep), \
                patch('engmem.bridge.resolve', return_value=self.scope), patch('engmem.wake.send') as send:
            frame, _ = self.bridge.recall(self.body)
        return frame, send

    def binding(self):
        return self.bridge.router.frame.call_args.kwargs['binding']

    def test_budget_gap_requests_capture_retry_without_granting_recall_or_turn_start(self):
        self.bridge._proof = Mock(return_value={'allowed':False,'state':'GAP','reason':'owner_export_incomplete_byte_budget'})
        self.bridge._turn_start = Mock()
        frame, send = self.call()
        send.assert_called_once_with(C.state_path(self.bridge.cfg,'capture-wake.sock'),'ses_component')
        self.assertEqual((frame['status'],frame['admission_state']),('unavailable','GAP'))
        self.bridge._turn_start.assert_not_called()
        self.bridge.router.frame.assert_not_called()
        self.assertEqual(self.slept,[])

    def test_other_gap_reasons_keep_the_existing_denial_without_capture_nudge(self):
        self.bridge._proof = Mock(return_value={'allowed':False,'state':'GAP','reason':'owner_journal_integrity'})
        self.bridge._turn_start = Mock()
        frame, send = self.call()
        send.assert_not_called();self.bridge._turn_start.assert_not_called();self.bridge.router.frame.assert_not_called()
        self.assertEqual((frame['status'],frame['admission_state']),('unavailable','GAP'))

    def test_already_captured_budget_gap_nudges_before_the_fast_denial_and_owner_read(self):
        self.bridge.store.admission.return_value={'state':'GAP','reason':'owner_export_incomplete_byte_budget','trust_epoch_id':'component-epoch'}
        self.bridge._proof=Mock(side_effect=AssertionError('fast denial must not read owner'))
        self.bridge._scope=Mock(side_effect=AssertionError('fast denial must not read scope'))
        frame,send=self.call()
        send.assert_called_once_with(C.state_path(self.bridge.cfg,'capture-wake.sock'),'ses_component')
        self.assertEqual((frame['status'],frame['admission_state']),('unavailable','GAP'))
        self.bridge._proof.assert_not_called();self.bridge._scope.assert_not_called();self.bridge.router.frame.assert_not_called()
        self.bridge.store.admission.return_value['trust_epoch_id']='old-epoch'
        _,send=self.call();send.assert_not_called()

    def test_cached_oversize_does_not_hide_budget_recovery_but_keeps_its_current_guard(self):
        from engmem.bridge import SessionAffineOwner
        primary=Mock(remote=True)
        self.bridge.owner=SessionAffineOwner(primary,lambda:primary)
        self.bridge.store.admission.return_value={'state':'GAP','reason':'owner_export_incomplete_byte_budget','trust_epoch_id':'component-epoch'}
        self.bridge._proof=Mock(side_effect=AssertionError('must not read owner'))
        with patch.object(SessionAffineOwner,'oversize',return_value=True) as oversized:
            frame,send=self.call();send.assert_called_once();oversized.assert_not_called()
            self.assertEqual(frame['admission_state'],'GAP')
            self.bridge.store.admission.return_value={'state':'CURRENT'}
            frame,send=self.call();send.assert_not_called();oversized.assert_called_once_with('ses_component')
            self.assertEqual(frame['reason'],'owner_snapshot_over_budget')
        self.bridge._proof.assert_not_called();self.bridge.router.frame.assert_not_called()

    def cold_owner(self):
        from engmem.bridge import SessionAffineOwner
        primary=Mock(remote=True)
        self.bridge.owner=SessionAffineOwner(primary,lambda:primary)
        self.bridge._warming_cold=Mock(return_value=True)
        self.bridge._proof=Mock(side_effect=AssertionError('warming must not read proof'))
        self.bridge._scope=Mock(side_effect=AssertionError('warming must not read scope'))
        self.bridge._turn_start=Mock(side_effect=AssertionError('warming must not admit turn start'))
        return SessionAffineOwner

    def test_cold_auto_recall_requests_capture_but_remains_unavailable_without_wait(self):
        owner_type=self.cold_owner()
        with patch.object(owner_type,'oversize',return_value=False):frame,send=self.call()
        self.assertEqual((frame['status'],frame['reason']),('unavailable','owner_snapshot_warming'))
        send.assert_called_once_with(C.state_path(self.bridge.cfg,'capture-wake.sock'),'ses_component')
        self.bridge._proof.assert_not_called();self.bridge._scope.assert_not_called()
        self.bridge._turn_start.assert_not_called();self.bridge.router.frame.assert_not_called()
        self.assertEqual(self.slept,[])

    def test_empty_query_disabled_scope_and_permanent_denial_do_not_send_warm_wake(self):
        owner_type=self.cold_owner()
        with patch.object(owner_type,'oversize',return_value=False):
            self.body['query']='';_,send=self.call();send.assert_not_called()
            self.body['query']='component query';self.bridge.cfg['retrieval']['auto_recall_directories']=[]
            _,send=self.call();send.assert_not_called()
            self.bridge.cfg['retrieval']['auto_recall_directories']=['/tmp']
            self.bridge.store.admission.return_value={'state':'QUARANTINED','reason':'integrity_refused'}
            _,send=self.call();send.assert_not_called()
        self.bridge._warming_cold.assert_not_called();self.bridge.router.frame.assert_not_called()

    def test_cached_oversize_still_returns_before_warm_wake(self):
        owner_type=self.cold_owner()
        with patch.object(owner_type,'oversize',return_value=True):frame,send=self.call()
        self.assertEqual(frame['reason'],'owner_snapshot_over_budget')
        send.assert_not_called();self.bridge._warming_cold.assert_not_called()

    def test_a_turn_start_admission_never_waits_and_binds_the_committed_revision(self):
        self.bridge._proof = Mock(return_value=self.lagging)
        self.bridge._turn_start = Mock(return_value=self.admitted)
        frame, send = self.call()
        self.assertEqual(frame['status'], 'available')
        self.assertEqual(self.slept, [])  # no admission wait at all
        self.assertEqual((self.binding()['owner_revision'], self.binding()['admission_state'], self.binding()['snapshot']),
                         ('e' * 64, 'CURRENT', 'turn_start'))
        self.assertEqual(self.binding()['as_of_journal_revision'], 7)
        self.assertNotIn('behind_turns', self.binding())
        # Re-checked after retrieval from the same cursor and identity; the exact proof is not repeated; capture is
        # still woken so the next turn sees this one.
        self.assertEqual(self.bridge._turn_start.call_count, 2)
        self.assertEqual(self.bridge._turn_start.call_args.kwargs, {'cursor': {'journal_revision': 7}, 'identity': 'i' * 64,
                                                                 'snapshot': None})  # not combined: no snapshot to hand over
        self.assertEqual(self.bridge._proof.call_count, 1)
        send.assert_called_once()

    def test_a_change_during_retrieval_withdraws_the_frame(self):
        self.bridge._proof = Mock(return_value=self.lagging)
        self.bridge._turn_start = Mock(side_effect=[self.admitted, {'allowed': False, 'state': 'LAGGING',
                                                                    'reason': 'turn_start_delta_not_append_only'}])
        frame, _ = self.call()
        self.assertEqual((frame['status'], frame['reason']), ('unavailable', 'owner_or_privacy_changed_during_retrieval'))
        self.assertEqual(frame['sources'], [])

    def test_capture_behind_by_earlier_turns_is_stated_in_the_binding(self):
        self.bridge._proof = Mock(return_value=self.lagging)
        self.bridge._turn_start = Mock(return_value={**self.admitted, 'behind_turns': 2})
        self.call()
        self.assertEqual(self.binding()['behind_turns'], 2)

    def test_a_denied_turn_start_keeps_the_old_bounded_wait(self):
        proofs = [self.lagging, self.lagging, self.current, self.current]
        self.bridge._proof = Mock(side_effect=lambda *a: proofs.pop(0) if len(proofs) > 1 else proofs[0])
        self.bridge._turn_start = Mock(return_value={'allowed': False, 'state': 'LAGGING', 'reason': 'turn_start_history_revised'})
        frame, _ = self.call()
        self.assertEqual(frame['status'], 'available')
        self.assertTrue(self.slept)  # waited for capture, as before
        self.assertEqual(self.binding()['owner_revision'], 'b' * 64)
        self.assertNotIn('snapshot', self.binding())
        self.bridge._turn_start.assert_called_once()

    def test_an_exactly_current_session_never_runs_the_turn_start_check(self):
        self.bridge._proof = Mock(return_value=self.current)
        self.bridge._turn_start = Mock()
        frame, _ = self.call()
        self.assertEqual(frame['status'], 'available')
        self.bridge._turn_start.assert_not_called()

    def test_the_check_failing_to_run_falls_back_to_the_wait(self):
        self.bridge._proof = Mock(return_value=self.lagging)
        self.bridge._turn_start_check = Mock(side_effect=RuntimeError('boom'))
        frame, _ = self.call()
        self.assertEqual((frame['status'], frame['reason']), ('unavailable', 'owner_revision_not_captured'))
        self.assertTrue(self.slept)

    def test_start_up_judges_recent_sessions_privacy_once(self):
        element = {'row_json': json.dumps({'data': {'text': 'hello'}})}
        self.bridge.owner = Mock()
        self.bridge.owner.snapshot.return_value = {'privacy_inputs': [element]}
        self.bridge.store.q.return_value = [('ses_component', json.dumps(self.scope.as_dict()))]
        self.bridge.hs = Mock()
        self.bridge.warm_caches(limit=1)
        judge = self.bridge._turn_privacy_judge()
        judge._judge = Mock(side_effect=AssertionError('judged again'))
        self.assertFalse(judge(element, 1))  # from the memo the warm-up filled

    def test_another_lagging_source_session_counts_under_the_same_rules(self):
        self.bridge.router.frame.return_value = ({'status': 'available', 'current_code_context': [],
                                                  'sources': [{'session': 'ses_other'}]}, {})
        self.bridge._proof = Mock(side_effect=lambda sid, *a: self.lagging if sid == 'ses_other' else self.current)
        self.bridge._turn_start = Mock(return_value=self.admitted)
        frame, _ = self.call()
        self.assertEqual(frame['status'], 'available')
        self.bridge._turn_start.assert_called_once()
        self.assertEqual(self.bridge._turn_start.call_args.args[0], 'ses_other')
        self.bridge._turn_start = Mock(return_value={'allowed': False, 'state': 'LAGGING', 'reason': 'turn_start_delta_not_append_only'})
        frame, _ = self.call()
        self.assertEqual(frame['reason'], 'source_owner_not_current')


if __name__ == '__main__':
    unittest.main()
