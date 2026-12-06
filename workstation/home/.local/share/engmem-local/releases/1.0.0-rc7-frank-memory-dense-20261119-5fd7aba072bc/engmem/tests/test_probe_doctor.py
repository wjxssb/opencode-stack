"""The chip's state comes from what each hop is doing, and a probe finds its own token."""
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from engmem import config as C, doctor
from engmem.probe import due, EVERY_SECONDS, owner_free, Probe, ProbeFailed, SETTLED_AFTER, SETTLED_EVERY_SECONDS


def hop(name, state='up', **extra):
    return {'hop': name, 'state': state, **extra}


GOOD = [hop('capture'), hop('l1_index'), hop('outbox', waiting=0), hop('deliver'), hop('gate'), hop('engine'), hop('bridge'), hop('probe')]


class Health(unittest.TestCase):
    def test_all_up_is_ok(self):
        self.assertEqual(doctor.health(GOOD), ('ok', None, None))

    def test_a_hop_down_is_named_first_in_travel_order(self):
        found = [hop('capture'), hop('l1_index'), hop('outbox'), hop('deliver'), hop('gate', 'down', why='connection refused'), hop('engine', 'down', why='x'), hop('bridge'), hop('probe')]
        state, reason, _ = doctor.health(found)
        self.assertEqual(state, 'error')
        self.assertEqual(reason, 'gate: connection refused')

    def test_a_release_not_yet_proven_is_verifying_not_an_error(self):
        self.assertEqual(doctor.health(GOOD, proven=False)[0], 'verifying')

    def test_a_probe_in_progress_is_verifying(self):
        self.assertEqual(doctor.health([*GOOD[:-1], hop('probe', 'behind', why='running')])[0], 'verifying')

    def test_a_backlog_says_how_many(self):
        self.assertEqual(doctor.health([hop('capture'), hop('outbox', 'behind', waiting=37), hop('probe')]), ('backlog', None, 37))


class Hops(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cfg = C.load(self.dir.name + '/none')
        self.cfg['state_dir'] = self.dir.name
        # Nothing listens here: the defaults name real services.
        self.cfg['bridge'].update(host='127.0.0.1', port=9)
        self.cfg['hindsight']['url'] = 'http://127.0.0.1:9'
        self.cfg['llm_gate'].update(listen_host='127.0.0.1', listen_port=9, token_file='gate.token')
        C.state_path(self.cfg, 'x')
        (C.state_path(self.cfg, 'secrets', 'gate.token')).write_text('t')
        self.cfg['secrets_dir'] = str(C.state_path(self.cfg, 'secrets', 'x').parent)

    def write(self, name, **value):
        path = C.state_path(self.cfg, 'status', name + '.json')
        path.write_text(json.dumps({'updated_at': time.time(), **value}))

    def by_name(self):
        return {hop['hop']: hop for hop in doctor.hops(self.cfg)}

    def test_each_hop_says_why_it_is_down(self):
        found = self.by_name()
        self.assertEqual(found['capture']['state'], 'down')
        self.assertEqual(found['deliver']['state'], 'down')
        for name in ('gate', 'engine', 'bridge'):
            self.assertEqual(found[name]['state'], 'down')
            self.assertTrue(found[name]['why'])

    def test_the_model_service_is_named_when_it_is_configured_and_not_there(self):
        self.assertEqual(self.by_name()['models'].get('skipped'), 'not configured')
        self.cfg.setdefault('retrieval', {}).update(rerank_low=-4, models_socket='/nonexistent/l1-models.sock')
        found = self.by_name()['models']
        self.assertEqual(found['state'], 'down')
        self.assertIn('exact and word search', found['why'])

        path = C.state_path(self.cfg, 'status', 'deliver.json')
        path.write_text(json.dumps({'updated_at': time.time() - doctor.STALE_SECONDS - 1}))
        self.assertEqual(self.by_name()['deliver']['state'], 'down')
        self.write('deliver')
        self.assertEqual(self.by_name()['deliver']['state'], 'up')

    def test_a_failed_probe_names_its_step(self):
        self.write('probe', ok=False, failed='recall: not within 120s')
        found = self.by_name()['probe']
        self.assertEqual((found['state'], found['why']), ('down', 'recall: not within 120s'))

    def test_the_outbox_counts_what_is_waiting_and_what_is_stuck(self):
        self.write('capture', counts={'deliveries': {'episodes:pending': 30, 'episodes:retry': 2, 'episodes:acked': 9, 'episodes:quarantined': 3}})
        found = self.by_name()['outbox']
        self.assertEqual((found['state'], found['waiting'], found['stuck']), ('behind', 32, 3))


class Rounds(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cfg = C.load(self.dir.name + '/none')
        self.cfg['state_dir'] = self.dir.name
        self.probe = Probe(self.cfg, store=None, wait=lambda s: None)

    def run_with(self, **steps):
        for name in ('_say', '_indexed', '_recalled', '_retained', '_deleted'):
            setattr(self.probe, name, steps.get(name, lambda *a: 1.0))
        self.probe._prove = lambda *a: self.__dict__.setdefault('proved', True)
        return self.probe.run_once()

    def test_a_whole_round_proves(self):
        value = self.run_with()
        self.assertTrue(value['ok'])
        self.assertTrue(self.proved)
        self.assertTrue(value['steps']['found_within_target'])

    def test_a_failure_says_where_and_proves_nothing(self):
        def missing(_):
            raise ProbeFailed('index', 'not within 120s')
        value = self.run_with(_indexed=missing)
        self.assertFalse(value['ok'])
        self.assertEqual(value['failed'], 'index: not within 120s')
        self.assertNotIn('proved', self.__dict__)

    def test_the_session_is_deleted_however_a_round_ends(self):
        deleted = []
        self.probe._owner = lambda path, body=None, **kw: deleted.append((path, kw.get('method')))
        def say(_):
            self.probe.session = 'ses_left'
            raise RuntimeError('boom')
        value = self.run_with(_say=say)
        self.assertFalse(value['ok'])
        self.assertTrue(any('ses_left' in path and method == 'DELETE' for path, method in deleted))

    def test_it_runs_less_often_once_settled(self):
        now = 1_000_000.0
        last = lambda passes, age, source='s': {'source': source, 'passes': passes, 'updated_at': now - age}
        self.assertTrue(due(None, 's', now))
        self.assertTrue(due(last(9, 1), 'new code', now))
        self.assertIsNone(due(last(0, 60), 's', now))
        self.assertTrue(due(last(SETTLED_AFTER - 1, EVERY_SECONDS + 1), 's', now))
        self.assertIsNone(due(last(SETTLED_AFTER, EVERY_SECONDS + 1), 's', now))
        self.assertTrue(due(last(SETTLED_AFTER, SETTLED_EVERY_SECONDS + 1), 's', now))
        self.assertTrue(due(last(SETTLED_AFTER, 1), 's', now, force=True))

    def test_what_a_crash_left_is_deleted_by_the_next_round(self):
        calls = []
        self.probe._owner = lambda path, body=None, **kw: (calls.append((path, kw.get('method'))), {'data': [{'id': 'ses_titled', 'title': 'Memory probe'}, {'id': 'ses_other', 'title': 'Work'}]})[1]
        self.probe._note('ses_noted')
        self.probe.sweep()
        deleted = [path for path, method in calls if method == 'DELETE']
        self.assertTrue(any('ses_noted' in path for path in deleted))
        self.assertTrue(any('ses_titled' in path for path in deleted))
        self.assertFalse(any('ses_other' in path for path in deleted))
        self.assertFalse(C.state_path(self.cfg, 'status', 'probe-session.json').exists())

    def test_it_does_not_run_while_the_owner_is_busy_or_activating(self):
        from unittest.mock import Mock
        def fake(units, busy):
            return lambda command, **kw: Mock(stdout=units if command[0] == 'systemctl' else busy)
        with patch('engmem.probe.subprocess.run', side_effect=fake('', 'idle\n')):
            self.assertIsNone(owner_free())
        with patch('engmem.probe.subprocess.run', side_effect=fake('ocsvc-update-1.service loaded active', 'idle')):
            self.assertEqual(owner_free(), 'owner_activation_under_way')
        with patch('engmem.probe.subprocess.run', side_effect=fake('', '3 sessions active')):
            self.assertEqual(owner_free(), 'owner_busy')
        with patch('engmem.probe.subprocess.run', side_effect=OSError()):
            self.assertTrue(owner_free().startswith('owner_state_unknown'))

    def test_capture_never_loads_the_probe(self):
        import subprocess, sys
        code = ("import sys; import engmem.cli, engmem.capture, engmem.coordinator, engmem.deliver, engmem.bridge, engmem.doctor, engmem.remote_status; "
                "sys.exit(1 if 'engmem.probe' in sys.modules else 0)")
        self.assertEqual(subprocess.run([sys.executable, '-c', code], capture_output=True).returncode, 0)
        from engmem import cli
        import inspect
        self.assertNotIn('probe', inspect.getsource(cli.cmd_capture))

    def test_it_has_a_directory_of_its_own(self):
        self.assertTrue(self.probe.directory.startswith(self.dir.name))
        self.assertTrue(self.probe.directory.endswith('probe'))

    def test_each_token_is_new(self):
        said = []
        self.run_with(_say=lambda token: said.append(token) or 1.0)
        self.run_with(_say=lambda token: said.append(token) or 1.0)
        self.assertNotEqual(*said)
        self.assertTrue(all(token.startswith('ENGPROBE-') for token in said))


if __name__ == '__main__':
    unittest.main()
