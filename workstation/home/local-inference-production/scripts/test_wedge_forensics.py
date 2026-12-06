import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import importlib.util

spec = importlib.util.spec_from_file_location('wedge_forensics', Path(__file__).with_name('wedge_forensics.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

REASON = 'OWNED_NVIDIA_RPC_STALLED_90S'


def ok(stdout='OUTPUT', returncode=0):
    return dict(argv=['x'], returncode=returncode, timeout=False, stdout=stdout,
                stderr='', stdout_bytes=len(stdout))


def timeout_step():
    return dict(argv=['x'], returncode=None, timeout=True, stdout='', stderr='TIMEOUT',
                stdout_bytes=0)


class WedgeForensicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.no_marker = self.dir / 'no-marker'
        self.gdb = self.dir / 'cuda-gdb-minimal'
        self.gdb.write_text('binary')
        self.gdb.chmod(0o755)
        self.apps = [dict(pid=4242, gpu_uuid='GPU-x', process_name='python3', used_memory_mib='15')]

    def tearDown(self):
        self.tmp.cleanup()

    def capture(self, **kwargs):
        patches = [patch.object(w, 'DISABLE_MARKER', self.no_marker),
                   patch.object(w, '_trusted_gdb', return_value=(self.gdb, None)),
                   patch.object(w, '_run', return_value=ok()),
                   patch.object(w, 'compute_apps', return_value=(ok(''), self.apps))]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return w.capture(self.dir, REASON, **kwargs)

    def test_ineligible_reason_skips_without_side_effects(self):
        with patch.object(w, '_run') as run:
            out = w.capture(self.dir, 'HEALTHY')
        self.assertEqual(out['state'], 'SKIPPED')
        run.assert_not_called()

    def test_disable_marker_skips(self):
        marker = self.dir / 'marker'
        marker.write_text('x')
        with patch.object(w, 'DISABLE_MARKER', marker), patch.object(w, '_run') as run:
            out = w.capture(self.dir, REASON)
        self.assertEqual(out['state'], 'SKIPPED')
        run.assert_not_called()

    def test_capture_collects_artifacts_and_seal(self):
        out = self.capture()
        self.assertEqual(out['state'], 'CAPTURED')
        names = set(out['seal'])
        for expected in ('nvidia-smi-q.txt', 'compute-apps.txt', 'proc-4242.txt',
                         'cuda-gdb-4242.txt', 'kernel-tail.txt', 'dmesg-tail.txt'):
            self.assertIn(expected, names)
        self.assertNotIn('manifest.json', names)
        self.assertTrue((self.dir / 'wedge' / 'manifest.json').exists())
        self.assertEqual(out['gpu_pids'], [4242])

    def test_capture_never_raises_when_every_step_times_out(self):
        with patch.object(w, 'DISABLE_MARKER', self.no_marker), \
                patch.object(w, '_trusted_gdb', return_value=(self.gdb, None)), \
                patch.object(w, '_run', side_effect=lambda *a, **k: timeout_step()), \
                patch.object(w, 'compute_apps', return_value=(timeout_step(), [])):
            out = w.capture(self.dir, REASON)
        self.assertEqual(out['state'], 'CAPTURED')

    def test_capture_survives_unwritable_run_dir(self):
        afile = self.dir / 'file'
        afile.write_text('x')
        out = w.capture(afile / 'child', REASON)
        self.assertEqual(out['state'], 'SKIPPED')
        self.assertTrue(any('mkdir failed' in e for e in out['errors']))

    def test_compute_apps_parses_only_valid_rows(self):
        with patch.object(w, '_run', return_value=ok('4242, GPU-abc, python3, 15\njunk\n7, GPU-def, python3, 12\n')):
            step, rows = w.compute_apps()
        self.assertEqual([r['pid'] for r in rows], [4242, 7])
        self.assertEqual(rows[0]['gpu_uuid'], 'GPU-abc')

    def test_budget_exhaustion_still_records_pids(self):
        out = self.capture(budget_s=5)
        self.assertEqual(out['state'], 'CAPTURED')
        self.assertTrue(any('budget exhausted before cuda-gdb' in e for e in out['errors']))
        self.assertEqual(out['gpu_pids'], [4242])
        self.assertFalse(any(name.startswith('cuda-gdb-') for name in out.get('seal', {})))

    def test_zero_budget_skips_all_steps_without_raising(self):
        out = self.capture(budget_s=0)
        self.assertEqual(out['state'], 'CAPTURED')
        self.assertEqual(out['gpu_pids'], [])
        self.assertTrue(any('budget exhausted' in e for e in out['errors']))

    def test_untrusted_gdb_is_refused_before_sudo(self):
        names = []
        with patch.object(w, 'DISABLE_MARKER', self.no_marker), \
                patch.object(w, '_trusted_gdb', return_value=(None, 'cuda-gdb digest mismatch')), \
                patch.object(w, '_run', side_effect=lambda args, **k: (names.append(args), ok())[1]), \
                patch.object(w, 'compute_apps', return_value=(ok(''), self.apps)):
            out = w.capture(self.dir, REASON)
        self.assertEqual(out['state'], 'CAPTURED')
        self.assertTrue(any('cuda-gdb refused' in e for e in out['errors']))
        self.assertFalse(any('cuda-gdb' in ' '.join(a for a in args) for args in names))

    def test_trusted_gdb_fails_closed_without_root_ownership(self):
        sums = self.dir / 'SHA256SUMS'
        digest = hashlib.sha256(self.gdb.read_bytes()).hexdigest()
        sums.write_text(f'{digest}  bin/cuda-gdb-minimal\n')
        with patch.object(w, 'CUDA_GDB', self.gdb), patch.object(w, 'SHA256SUMS', sums):
            gdb, error = w._trusted_gdb()
        self.assertIsNone(gdb)
        self.assertIn('root-owned', error)

    def test_trusted_gdb_fails_closed_on_digest_mismatch(self):
        sums = self.dir / 'SHA256SUMS'
        sums.write_text('0' * 64 + '  bin/cuda-gdb-minimal\n')
        with patch.object(w, 'CUDA_GDB', self.gdb), patch.object(w, 'SHA256SUMS', sums), \
                patch.object(w.stat, 'ST_UID', getattr(w.stat, 'ST_UID', 0)):
            gdb, error = w._trusted_gdb()
        self.assertIsNone(gdb)
        self.assertTrue('root-owned' in error or 'digest' in error)

    def test_budget_env_is_parsed_lazily_and_safely(self):
        with patch.dict('os.environ', {'WEDGE_FORENSICS_BUDGET_S': 'not-a-number'}):
            self.assertEqual(w._budget_seconds(None), 100.0)
        with patch.dict('os.environ', {'WEDGE_FORENSICS_BUDGET_S': '42'}):
            self.assertEqual(w._budget_seconds(None), 42.0)
        self.assertEqual(w._budget_seconds('7.5'), 7.5)

    def test_seal_failure_does_not_raise_or_lose_state(self):
        real_save = w._save

        def flaky_save(path, value):
            if path.name == 'manifest.json':
                raise OSError('disk full')
            return real_save(path, value)

        with patch.object(w, 'DISABLE_MARKER', self.no_marker), \
                patch.object(w, '_trusted_gdb', return_value=(self.gdb, None)), \
                patch.object(w, '_run', return_value=ok()), \
                patch.object(w, 'compute_apps', return_value=(ok(''), self.apps)), \
                patch.object(w, '_save', side_effect=flaky_save):
            out = w.capture(self.dir, REASON)
        self.assertEqual(out['state'], 'CAPTURED')
        self.assertTrue(any('seal failed' in e for e in out['errors']))


if __name__ == '__main__':
    unittest.main(verbosity=2)
