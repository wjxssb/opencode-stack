import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SOURCE = Path(__file__).with_name('files.py')
spec = importlib.util.spec_from_file_location('files', SOURCE)
files = importlib.util.module_from_spec(spec); spec.loader.exec_module(files)

class FilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='opencode-files-test-')
        self.home = Path(self.tmp.name)
        self.root = self.home / 'opencode'; self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, str(SOURCE), '--home', str(self.home), *args],
                                env={**os.environ, 'OPENCODE_FILES_BOUND_HOME': str(self.home)}, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return json.loads(result.stdout if success else result.stderr)

    def test_schema_via_symlink_resolves_release_schemas(self):
        link = self.home / 'opencode-files'
        link.symlink_to(SOURCE.resolve())
        result = subprocess.run([str(link), '--home', str(self.home), 'schema'],
                                env={**os.environ, 'OPENCODE_FILES_BOUND_HOME': str(self.home)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        schema = json.loads(result.stdout)
        self.assertEqual(schema['controller'], json.loads(SOURCE.with_name('control.schema.json').read_text()))
        self.assertEqual(schema['handoff'], json.loads(SOURCE.with_name('handoff.schema.json').read_text()))

    def test_task_lifecycle_and_unique_concurrent_names(self):
        first = self.cli('new', 'fix-editor', '--session', 'fixture-session')
        second = self.cli('new', 'fix-editor')
        self.assertNotEqual(first['directory'], second['directory'])
        directory = Path(first['directory'])
        self.assertEqual({p.name for p in directory.iterdir() if p.is_dir()}, set(files.PARTS))
        (directory / 'deliverables/report.txt').write_text('reviewable result')
        result = self.cli('finish', str(directory), '--state', 'partial')
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['deliverables'], ['deliverables/report.txt'])
        self.assertTrue((self.root / 'deliverables' / directory.name).is_symlink())
        self.assertEqual((directory / 'task.json').stat().st_mode & 0o777, 0o600)
        self.cli('finish', str(self.home), success=False)
        self.cli('new', '../escape', success=False)

    def test_continue_takes_a_package_over_without_touching_its_files(self):
        first = self.cli('new', 'long-job', '--session', 'ses_a')
        directory = Path(first['directory'])
        (directory / 'evidence/run.txt').write_text('first session')
        self.cli('finish', str(directory), '--state', 'partial')
        (directory / 'evidence/later.txt').write_text('added after it was closed')
        doctor = subprocess.run([sys.executable, str(SOURCE), '--home', str(self.home), 'doctor', '--json'],
                                env={**os.environ, 'OPENCODE_FILES_BOUND_HOME': str(self.home)}, capture_output=True, text=True)
        self.assertIn('UNREGISTERED_DURABLE_FILE', {i['code'] for i in json.loads(doctor.stdout)['issues']})
        taken = self.cli('continue', str(directory), '--session', 'ses_b')
        self.assertEqual((taken['state'], taken['session'], taken['directory']), ('active', 'ses_b', str(directory)))
        self.assertEqual({k: taken['continued'][k] for k in ('from_session', 'from_state')}, {'from_session': 'ses_a', 'from_state': 'partial'})
        self.assertIsNone(taken['handoff'])
        view = json.loads((directory / 'task.json').read_text())
        self.assertEqual((view['state'], view['session'], view['continued']), ('active', 'ses_b', taken['continued']))
        self.assertEqual(json.loads(files.session_file(self.root, 'ses_b').read_text())['directory'], str(directory))
        self.assertEqual((directory / 'evidence/run.txt').read_text(), 'first session')
        # What was added while it was closed is pending again, not drift, and the next finish adopts it.
        self.assertEqual({i['code'] for i in self.cli('doctor', '--json')['issues']}, {'PENDING_COLLECTION'})
        # The same session again changes nothing; a later one takes it from there.
        again = self.cli('continue', str(directory), '--session', 'ses_b')
        self.assertEqual(again['continued'], taken['continued'])
        self.cli('finish', str(directory))
        state = self.cli('status')
        self.assertEqual(next(t for t in state['tasks'] if t['directory'] == str(directory))['state'], 'complete')
        self.assertEqual(self.cli('doctor', '--json')['status'], 'PASS')
        self.cli('continue', str(self.home / 'nowhere'), success=False)
        self.cli('continue', str(self.home), success=False)

    def test_active_session_reuses_exact_task_binding(self):
        first = self.cli('new', 'same-task', '--session', 'ses_a')
        second = self.cli('new', 'same-task', '--session', 'ses_a')
        self.assertEqual(first['directory'], second['directory'])
        binding = files.session_file(self.root, 'ses_a')
        self.assertEqual(json.loads(binding.read_text())['directory'], first['directory'])
        self.cli('finish', first['directory'])
        self.assertEqual(json.loads(binding.read_text())['state'], 'complete')

    def old_report(self):
        p = self.home / 'architecture-audit-20260101.md'; p.write_text('original evidence\n')
        old = time.time() - 172800; os.utime(p, (old, old)); return p

    def test_relocation_roundtrip_identity_and_conflicts(self):
        p = self.old_report(); before = files.fingerprint(p)
        plan = self.cli('plan'); self.assertEqual(len(plan['moves']), 1)
        applied = self.cli('apply', plan['plan'])
        self.assertFalse(p.exists()); self.assertEqual(applied['moved'], 1)
        dest = Path(plan['moves'][0]['to']); self.assertEqual(files.fingerprint(dest), before)
        p.write_text('new occupant')
        self.cli('rollback', applied['receipt'], success=False)
        self.assertEqual(dest.read_text(), 'original evidence\n')
        p.unlink(); self.cli('rollback', applied['receipt'])
        self.assertEqual(files.fingerprint(p), before)

    def test_new_runtime_reference_and_changed_bytes_refuse_stale_plan(self):
        p = self.old_report(); plan = self.cli('plan')
        config = self.home / '.config/tool'; config.mkdir(parents=True)
        (config / 'runner.py').write_text('source = ' + repr(str(p)))
        self.cli('apply', plan['plan'], success=False)
        (config / 'runner.py').unlink(); p.write_text('changed after plan')
        self.cli('apply', plan['plan'], success=False)
        self.assertTrue(p.exists())

    def test_catalog_is_idempotent_and_does_not_pin_its_own_links(self):
        p = self.old_report()
        self.cli('catalog'); self.cli('catalog')
        plan = self.cli('plan'); self.assertEqual(len(plan['moves']), 1)
        self.assertTrue((self.root / 'shelf/records' / p.name).is_symlink())
        self.assertTrue((self.root / '书架.html').exists())

if __name__ == '__main__':
    unittest.main()
