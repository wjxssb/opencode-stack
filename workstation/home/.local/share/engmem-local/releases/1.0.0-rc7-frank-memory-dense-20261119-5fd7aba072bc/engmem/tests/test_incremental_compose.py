"""A capture commit composes only the turns it can have changed. Composing every turn re-read and re-verified the whole
session on every commit: 4-5 s on a long one, 83% of capture's time on 2026-11-05, with nothing to compose on most commits."""
import json
import time
import unittest
from unittest.mock import patch

from engmem.coordinator import Coordinator
from engmem.privacy import Redactor
from engmem.tests import test_coordinator as T

SID = 'ses_test'


class Fixture:
    setUp, add, sync = T.CoordinatorBoundary.setUp, T.CoordinatorBoundary.add, T.CoordinatorBoundary.sync
    rev = 0

    def step(self, mid, kind, data):
        self.rev += 1
        return self.add(mid, kind, data, self.rev)

    def turn(self, name, text='Remember this'):
        self.step('msg_user_' + name, 'user', {'text': text + ' ' + name})
        self.step('msg_tool_' + name, 'shell', {'command': 'run ' + name, 'output': 'ok', 'exit': 0, 'status': 'completed',
                                                'time': {'created': 1000 + self.rev, 'completed': 1001 + self.rev}})
        self.step('msg_idle_' + name, 'idle', {'outcome': 'success'})

    def episodes(self, store=None):
        return {r[0]: (r[1], r[2]) for r in (store or self.store).q('SELECT episode_id,revision,status FROM episodes')}

    def retains(self):
        return self.store.q("SELECT count(*) FROM deliveries WHERE action='retain'")[0][0]

    def loads(self):
        return patch.object(self.store, 'session_records_in_order', wraps=self.store.session_records_in_order)

    def from_scratch(self):
        """What composing the whole session gives now."""
        fresh = Coordinator(self.cfg, self.store, self.reader, Redactor(b'r' * 32))
        info = self.store.session(SID)['info']
        return {ep['episode_id']: ep['revision'] for ep in fresh._composed(SID, self.scope, info)}


class Incremental(Fixture, unittest.TestCase):
    def test_a_commit_inside_an_open_turn_reads_no_session(self):
        self.turn('one')
        self.sync()
        self.step('msg_user_open', 'user', {'text': 'Working on it'})
        with self.loads() as load:
            self.assertEqual(self.sync()['state'], 'CURRENT')
        load.assert_not_called()

    def test_a_commit_that_closes_a_turn_reads_only_that_turn_and_matches_a_full_composition(self):
        self.turn('one')
        self.turn('two')
        self.sync()
        before = self.episodes()
        self.turn('three')
        with self.loads() as load:
            self.sync()
        self.assertTrue(load.call_args.kwargs.get('since'))
        after = self.episodes()
        self.assertEqual(len(after), 3)
        self.assertEqual({k: v for k, v in after.items() if k in before}, before)
        self.assertEqual({k: v[0] for k, v in after.items()}, self.from_scratch())

    def test_a_revised_message_in_a_closed_turn_recomposes_it(self):
        self.turn('one')
        self.turn('two')
        self.sync()
        self.rev += 1
        mutation = self.add('msg_user_one', 'user', {'text': 'Corrected statement'}, self.rev)
        mutation['row']['time_created'] = 1001
        self.sync()
        self.assertEqual({k: v[0] for k, v in self.episodes().items()}, self.from_scratch())
        self.assertEqual(self.retains(), 3)

    def test_a_deleted_message_recomposes_from_the_start(self):
        self.turn('one')
        self.turn('two')
        self.sync()
        self.rev += 1
        self.add('msg_tool_one', 'shell', {}, self.rev, op='delete')
        with self.loads() as load:
            self.sync()
        self.assertTrue(any('since' not in c.kwargs or not c.kwargs['since'] for c in load.call_args_list))
        self.assertEqual({k: v[0] for k, v in self.episodes().items() if v[1] == 'current'}, self.from_scratch())

    def test_a_new_title_recomposes_every_turn(self):
        self.turn('one')
        self.turn('two')
        self.sync()
        self.snap['session']['title'] = 'Renamed'
        self.step('msg_user_open', 'user', {'text': 'Next'})
        self.sync()
        self.assertEqual({k: v[0] for k, v in self.episodes().items()}, self.from_scratch())
        self.assertEqual(self.retains(), 4)

    def test_a_withdrawn_episode_still_returns(self):
        self.turn('one')
        self.sync()
        eid = next(iter(self.episodes()))
        with self.store.tx() as db:
            self.coordinator._withdraw(db, SID, self.scope, 'owner_scope_unavailable')
        self.step('msg_user_open', 'user', {'text': 'Back'})
        self.sync()
        self.assertEqual(self.episodes()[eid][1], 'current')

    def test_an_episode_withdrawn_for_good_does_not_keep_forcing_full_reads(self):
        self.turn('one')
        self.sync()
        eid = next(iter(self.episodes()))
        ep = self.store.episode(eid)
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:' + SID + ':unrelated', None, 'x')
            db.execute("UPDATE episodes SET status='deleted' WHERE episode_id=?", (eid,))
            self.store.add_tombstone(db, f"episode:{eid}:{ep['revision']}", None, 'tombstone')
        self.step('msg_user_a', 'user', {'text': 'First'})
        self.sync()
        self.step('msg_user_b', 'user', {'text': 'Second'})
        with self.loads() as load:
            self.sync()
        load.assert_not_called()

    def test_a_new_process_composes_the_whole_session_once(self):
        self.turn('one')
        self.sync()
        self.coordinator = Coordinator(self.cfg, self.store, self.reader, Redactor(b'r' * 32))
        self.step('msg_user_open', 'user', {'text': 'Next'})
        with self.loads() as load:
            self.sync()
        load.assert_called()
        self.step('msg_user_more', 'user', {'text': 'More'})
        with self.loads() as load:
            self.sync()
        load.assert_not_called()

    def test_the_whole_session_is_composed_again_after_an_hour(self):
        self.turn('one')
        self.sync()
        title, at = self.coordinator._full_compose[SID]
        self.coordinator._full_compose[SID] = (title, at - 3601)
        self.step('msg_user_open', 'user', {'text': 'Next'})
        with self.loads() as load:
            self.sync()
        load.assert_called()

    def test_every_commit_of_a_long_session_matches_a_full_composition(self):
        for n in range(6):
            self.turn(str(n))
            self.sync()
            self.step('msg_extra_%d' % n, 'user', {'text': 'Between %d' % n})
            self.sync()
            self.assertEqual({k: v[0] for k, v in self.episodes().items()}, self.from_scratch(), n)
        self.assertEqual(self.retains(), 6)

    def test_a_turn_with_a_late_idle_marker_keeps_its_records(self):
        # Equal timestamps are ordered by record id, as turns() orders them.
        self.turn('one')
        self.sync()
        self.step('msg_user_two', 'user', {'text': 'Two'})
        self.sync()
        self.step('msg_idle_two', 'idle', {'outcome': 'success'})
        self.sync()
        ep = next(self.store.episode(k) for k in self.episodes() if 'Two' in self.store.episode(k)['doc']['text'])
        self.assertEqual(ep['doc']['user_count'], 1)
        self.assertEqual({k: v[0] for k, v in self.episodes().items()}, self.from_scratch())

    def test_an_idle_marker_with_no_time_composes_the_whole_session(self):
        self.turn('one')
        self.sync()
        self.step('msg_user_two', 'user', {'text': 'Two'})
        with self.store.tx() as db:
            db.execute("UPDATE evidence SET event_time=NULL WHERE session_id=? AND event_type='projected_transition'", (SID,))
        with self.loads() as loads:
            self.sync()
        self.assertTrue(loads.call_args_list)
        self.assertIsNone(loads.call_args_list[-1].kwargs.get('since'))


class Phases(Fixture, unittest.TestCase):
    def test_a_sync_says_where_its_time_went(self):
        self.turn('one')
        self.sync()
        phases = self.coordinator.sync_phases
        for key in ('owner_ms', 'normalize_ms', 'commit_ms'):
            self.assertIsInstance(phases[key], float, key)


if __name__ == '__main__':
    unittest.main()
