"""Reading starts from the sealed Registry: what it gives is what a replay of the whole Ledger gives, and anything else is a replay."""
import json
import os
from pathlib import Path
import random
import threading
import unittest
from unittest.mock import patch
import control
from control import Conflict, Controller, encoded, facts
from test_doctor import Fixture


class ResumeTests(Fixture):
    def replayed(self, replay=Controller.replay):
        c = Controller(self.root); replay(c); return c.state

    def counted(self, call):
        """What it returns, and how often it replayed the Ledger on the way."""
        times = []; replay = Controller.replay
        def counting(c, *args, **kwargs):
            times.append(1); return replay(c, *args, **kwargs)
        with patch.object(Controller, 'replay', counting):
            return call(), len(times)

    def assertSame(self, state=None):
        state = state or Controller(self.root).read(); truth = self.replayed()
        self.assertEqual(state, truth)
        # The order of the Ledger too: a session's packages and the reports are listed in it.
        self.assertEqual([list(state[part]) for part in ('artifacts', 'operations', 'pending')], [list(truth[part]) for part in ('artifacts', 'operations', 'pending')])

    def write(self, path, text, op, ok=True):
        c = Controller(self.root); self.assertEqual(c.native_prepare([str(path)], {}, op, {'agent': 'build'})['status'], 'PREPARED')
        if ok:
            path.write_text(text)
        return Controller(self.root).native_finish(op, ok)

    def test_any_history_reads_the_same_as_its_replay_and_replays_nothing(self):
        rng = random.Random(20261222); live = []; packages = [self.package]; done = set(); refused = []
        kinds = ('publish', 'write', 'again', 'abort', 'move', 'archive', 'restore', 'relate', 'accept', 'package', 'finish', 'continue')
        def step(i, kind):
            c = Controller(self.root)
            package = rng.choice(packages); rows = c.read()['artifacts']; managed = [key for key in live if rows[key]['state'] == 'managed']
            if kind == 'publish': live.append(self.publish(f'p{i}.txt', package)['artifact_id'])
            elif kind == 'write': live.append(self.write(package / f'source/w{i}.txt', str(i), f'write-{i}')['artifacts'][0]['artifact_id'])
            elif kind == 'abort': self.assertEqual(self.write(package / f'source/a{i}.txt', '', f'abort-{i}', ok=False)['status'], 'ABORTED')
            elif kind == 'package': packages.append(Path(c.package_new(f'job-{i}', session='ses_fixture')['directory']))
            elif kind == 'finish': c.package_finish(package, rng.choice(('complete', 'partial')))
            elif kind == 'continue': c.package_continue(package, session='ses_other')
            elif not managed: return
            else:
                row = rows[rng.choice(managed)]; path = Path(row['canonical_path'])
                if kind == 'again': self.write(path, f'again {i}', f'again-{i}')
                elif kind == 'move': c.mutate('move', row['artifact_id'], row['revision'], str(package / f'evidence/m{i}.txt'))
                elif kind == 'archive': c.mutate('archive', row['artifact_id'], row['revision'])
                elif kind == 'relate' and len(managed) > 1: c.relate(row['artifact_id'], row['revision'], [next(k for k in managed if k != row['artifact_id'])] if not row['inputs'] else [])
                elif kind == 'accept': path.write_text(f'changed {i}'); c.accept(row['artifact_id'], row['revision'], 'fixture')
                elif kind == 'restore':
                    gone = [key for key in live if rows[key]['state'] == 'archived']
                    if not gone: return
                    c.mutate('restore', gone[0], rows[gone[0]]['revision'])
                else: return
            done.add(kind)
        def walk():
            for i, kind in enumerate([*('publish', 'write') * 3, *(kind for _ in range(7) for kind in rng.sample(kinds, len(kinds)))]):
                try: step(i, kind)
                except Conflict as error: refused.append(str(error))
                if i % 9 == 0: self.assertSame()  # its own replay is not counted
        self.assertEqual(self.counted(walk)[1], 0); self.assertSame(); self.assertEqual(self.c.doctor()['codes'], {})
        self.assertEqual([error for error in refused if 'cycle' not in error], [])  # two random relations may close a circle; that is refused
        self.assertEqual(done, set(kinds))

    def test_an_edited_older_or_half_written_registry_is_never_an_answer(self):
        row = self.publish(); truth = self.replayed(); registry, seal = self.c.registry.read_bytes(), self.c.seal.read_bytes()
        self.assertEqual(self.counted(lambda: Controller(self.root).read()), (truth, 0))
        lie = json.loads(registry); lie['artifacts'][row['artifact_id']]['state'] = 'tombstoned'
        older = json.loads(registry); older['source'] = {**older['source'], 'bytes': older['source']['bytes'] - 1}
        def broken(path, data):
            if data is None: path.unlink()
            else: path.write_bytes(data)
        for name, path, data in (('a fact changed by hand', self.c.registry, encoded(lie)), ('another position', self.c.registry, encoded(older)), ('cut short', self.c.registry, registry[:-40]),
                                 ('gone', self.c.registry, None), ('no seal', self.c.seal, None), ('an empty seal', self.c.seal, b''), ('a seal that is a list', self.c.seal, b'[]'),
                                 ('another tip', self.c.seal, encoded({**json.loads(seal), 'tip': 'event_1_000000000000'}))):
            broken(path, data)
            self.assertEqual(self.counted(lambda: Controller(self.root).read()), (truth, 1), name)
            self.c.registry.write_bytes(registry); self.c.seal.write_bytes(seal)
        # What another version of the controller derived is derived again, once.
        with patch.object(control, 'DERIVED_BY', 'another version'):
            self.assertEqual(self.counted(lambda: Controller(self.root).read()), (truth, 1))
            self.assertEqual(self.counted(lambda: self.write(self.package / 'source/c.txt', 'c', 'c'))[1], 1)  # the first operation of the new one replays, and seals
            self.assertEqual(self.counted(lambda: Controller(self.root).read())[1], 0)
        # An edit of the Registry never reaches the next operation either.
        self.c.registry.write_bytes(encoded(lie)); self.write(self.package / 'source/d.txt', 'd', 'd'); self.assertSame(); self.assertEqual(self.c.doctor()['codes'], {})

    def test_a_changed_ledger_is_refused_as_before(self):
        self.publish(); self.publish('b.txt'); good = self.c.ledger.read_bytes()
        for name, bad in (('one byte in the past', good.replace(b'original', b'0riginal', 1) if b'original' in good else good[:300] + b'x' + good[301:]), ('its end cut off', good[:-1]), ('shorter', good[:good.rfind(b'\n', 0, -1) + 1])):
            self.c.ledger.write_bytes(bad); c = Controller(self.root)
            if name == 'shorter':
                self.assertEqual(self.counted(c.read)[1], 1); self.assertSame(c.state)
            else:
                with self.assertRaises(Conflict, msg=name): c.read()
                with self.assertRaises(Conflict, msg=name): c.package_new('never')
                self.assertEqual(self.c.ledger.read_bytes(), bad)
            self.c.ledger.write_bytes(good)
        self.assertSame()

    def test_a_crash_before_the_views_are_written_is_made_up_for(self):
        with patch.object(Controller, 'project', lambda c: None):  # it died right after the commit
            other = Path(Controller(self.root).package_new('other', session='ses_other')['directory']); Controller(self.root).package_finish(self.package, 'partial')
        self.assertFalse((other / 'task.json').exists())
        self.assertEqual(set(self.c.doctor()['codes']), {'REGISTRY_STALE', 'GRAPH_STALE', 'PACKAGE_VIEW_STALE', 'PACKAGE_VIEW_MISSING'})
        state, replays = self.counted(lambda: Controller(self.root).read()); self.assertEqual(replays, 0); self.assertSame(state)
        # It died while it wrote the views: with the Registry written before them, nothing would know that they are old.
        def dying(path, data):
            if Path(path).name == 'task.json': raise SystemExit('killed')
            write(path, data)
        write = control.atomic_bytes
        with patch.object(control, 'atomic_bytes', dying), self.assertRaises(SystemExit): Controller(self.root).package_new('third', session='ses_third')
        self.assertIn('PACKAGE_VIEW_MISSING', self.c.doctor()['codes'])
        # The next operation, on something else, writes what the dead ones owed.
        self.write(other / 'source/a.txt', 'a', 'a'); self.assertEqual(self.c.doctor()['codes'], {})
        self.assertEqual(json.loads((self.package / 'task.json').read_text())['state'], 'partial')

    def test_a_write_in_progress_is_pending_and_nothing_else(self):
        before = self.c.registry.read_bytes(); path = self.package / 'source/a.txt'
        Controller(self.root).native_prepare([str(path)], {}, 'op-one', {'agent': 'build'})
        self.assertEqual(self.c.registry.read_bytes(), before); self.assertIn('op-one', Controller(self.root).read()['pending'])
        self.assertEqual(self.c.doctor()['codes'], {'PENDING_OPERATION': 1})
        with self.assertRaisesRegex(Conflict, 'ARTIFACT_BUSY'): Controller(self.root).native_prepare([str(path)], {}, 'op-two', {'agent': 'build'})
        path.write_text('a'); Controller(self.root).native_finish('op-one', True); self.assertEqual(self.c.doctor()['codes'], {}); self.assertSame()

    def test_the_files_of_a_package_are_one_batch(self):
        for i in range(12): (self.package / f'evidence/{i:02}.txt').write_text(str(i))
        written = []; write = control.atomic_bytes
        def noted(path, data): written.append(Path(path).name); write(path, data)
        with patch.object(control, 'atomic_bytes', noted):
            _, replays = self.counted(lambda: Controller(self.root).collect_package(self.package))
        self.assertEqual((replays, written.count('registry.json'), written.count('graph.json')), (0, 1, 1)); self.assertSame(); self.assertEqual(self.c.doctor()['codes'], {})
        # Refused half way: what was committed stays, and its views are written.
        for i in range(12, 18): (self.package / f'evidence/{i:02}.txt').write_text(str(i))
        register = Controller.register
        def refusing(c, path, *args, **kwargs):
            if path.endswith('15.txt'): raise Conflict('refused half way')
            return register(c, path, *args, **kwargs)
        with patch.object(Controller, 'register', refusing), self.assertRaisesRegex(Conflict, 'half way'): Controller(self.root).collect_package(self.package)
        self.assertEqual(self.c.doctor()['codes'], {'PENDING_COLLECTION': 3}); self.assertSame()
        # Nothing to do writes nothing.
        Controller(self.root).collect_package(self.package); written.clear()
        with patch.object(control, 'atomic_bytes', noted): Controller(self.root).collect_package(self.package)
        self.assertEqual(written, [])

    def test_only_what_changed_is_written(self):
        others = [Path(self.c.package_new(f'job-{i}')['directory']) for i in range(4)]; stamps = {p: (p / 'task.json').stat().st_mtime_ns for p in others}
        self.write(self.package / 'source/a.txt', 'a', 'a'); self.assertEqual({p: (p / 'task.json').stat().st_mtime_ns for p in others}, stamps)
        # A rebuild that is asked for writes all of them.
        (others[0] / 'task.json').unlink(); (self.root / 'graph.json').write_text('{}')
        self.assertEqual(self.cli('graph', 'rebuild').returncode, 0); self.assertTrue((others[0] / 'task.json').exists()); self.assertEqual(self.c.doctor()['codes'], {})
        self.assertEqual(facts(json.loads((self.root / 'graph.json').read_text())), facts(self.c.graph(self.c.read()))); self.assertEqual(json.loads(self.cli('graph', 'validate').stdout)['status'], 'PASS')

    def test_a_reader_between_the_registry_and_its_seal_waits_for_the_writer(self):
        ready, go = threading.Event(), threading.Event(); write = control.atomic_json
        def slow(path, value):
            if Path(path).name == 'registry.seal': ready.set(); go.wait(5)
            write(path, value)
        with patch.object(control, 'atomic_json', slow):
            writer = threading.Thread(target=self.publish); writer.start(); self.assertTrue(ready.wait(5))
            threading.Timer(0.3, go.set).start(); state, replays = self.counted(lambda: Controller(self.root).read()); writer.join()
        self.assertEqual(replays, 0); self.assertSame(state)

    def test_an_event_that_cannot_follow_is_not_written(self):
        before = self.c.ledger.read_bytes()
        with self.c.locked():
            state = self.c.state
            for phase, data in (('COMMIT', {}), ('COMMIT', {'changes': [], 'result': {}}), ('INIT', {'workspace': {'id': 'ws_x', 'root': 'x'}})):
                with self.assertRaises(Conflict): self.c.append(phase, 'fixture', 'op-none', data)
            self.assertIs(self.c.state, state)
        self.assertEqual(self.c.ledger.read_bytes(), before); self.assertSame()


if __name__ == '__main__':
    unittest.main()
