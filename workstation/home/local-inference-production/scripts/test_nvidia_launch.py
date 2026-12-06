import unittest
import tempfile
import importlib.util
from pathlib import Path
from unittest.mock import patch, Mock
import subprocess

spec = importlib.util.spec_from_file_location(
    'nvidia_launch',
    Path(__file__).with_name('nvidia-launch.py')
)
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)


class NvidiaLaunchTests(unittest.TestCase):
    def test_historical_incidents_bypassed(self):
        # Historical campaign intents must never block startup
        self.assertEqual(nl.l.reject_unresolved_campaign_intents(), [])
        self.assertEqual(list(nl.l.campaign_intents()), [])

    @patch('time.sleep')
    @patch('subprocess.check_output')
    @patch('subprocess.run')
    def test_check_current_state_pass(self, mock_run, mock_check_output, mock_sleep):
        def check_output_router(cmd, **kwargs):
            cmd_str = ' '.join(str(x) for x in cmd)
            if 'query-gpu' in cmd_str:
                return (
                    "GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584, 570.124.06, None\n"
                    "GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175, 570.124.06, None"
                )
            elif 'query-compute-apps' in cmd_str:
                return ""
            elif 'cuda_peer_probe' in cmd_str:
                return "CUDA_PEER_PROBE: dev0->dev1=1 dev1->dev0=1"
            return ""

        mock_check_output.side_effect = check_output_router
        mock_run.return_value = Mock(returncode=0, stdout="pass", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            model_dir = Path(tmpdir) / "model"
            model_dir.mkdir()
            (model_dir / "config.json").write_text("{}")

            with patch.object(nl, 'EXPECTED_GPU_UUIDS', {'GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584', 'GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175'}), \
                 patch.object(nl, 'MODEL_DIR', model_dir):
                # Should pass without throwing
                nl.check_current_state()

    @patch('time.sleep')
    @patch('subprocess.check_output')
    def test_check_current_state_stale_compute_fails(self, mock_check_output, mock_sleep):
        def check_output_router(cmd, **kwargs):
            cmd_str = ' '.join(str(x) for x in cmd)
            if 'query-gpu' in cmd_str:
                return (
                    "GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584, 570.124.06, None\n"
                    "GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175, 570.124.06, None"
                )
            elif 'query-compute-apps' in cmd_str:
                return "9999\n"
            return ""

        mock_check_output.side_effect = check_output_router
        with self.assertRaisesRegex(RuntimeError, "GPU still owned by stale process: pids=\\[9999\\]"):
            nl.check_current_state()

    @patch('time.sleep')
    @patch('subprocess.check_output')
    def test_check_current_state_driver_unhealthy_fails(self, mock_check_output, mock_sleep):
        mock_check_output.return_value = (
            "GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584, 570.124.06, Reboot\n"
            "GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175, 570.124.06, None"
        )
        with self.assertRaisesRegex(RuntimeError, "GPU missing or driver not ready: Driver unhealthy"):
            nl.check_current_state()

    @patch('time.sleep')
    @patch('subprocess.check_output')
    def test_check_current_state_p2p_failure_fails(self, mock_check_output, mock_sleep):
        def check_output_router(cmd, **kwargs):
            cmd_str = ' '.join(str(x) for x in cmd)
            if 'query-gpu' in cmd_str:
                return (
                    "GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584, 570.124.06, None\n"
                    "GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175, 570.124.06, None"
                )
            elif 'query-compute-apps' in cmd_str:
                return ""
            elif 'cuda_peer_probe' in cmd_str:
                return "CUDA_PEER_PROBE: dev0->dev1=0 dev1->dev0=0"
            return ""

        mock_check_output.side_effect = check_output_router
        with patch('subprocess.run', return_value=Mock(returncode=0, stdout="", stderr="")):
            with self.assertRaisesRegex(RuntimeError, "P2P failed: CUDA_PEER_PROBE: dev0->dev1=0 dev1->dev0=0"):
                nl.check_current_state()

    @patch('time.sleep')
    @patch('subprocess.check_output')
    @patch('subprocess.run')
    def test_check_current_state_missing_model_fails(self, mock_run, mock_check_output, mock_sleep):
        def check_output_router(cmd, **kwargs):
            cmd_str = ' '.join(str(x) for x in cmd)
            if 'query-gpu' in cmd_str:
                return (
                    "GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584, 570.124.06, None\n"
                    "GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175, 570.124.06, None"
                )
            elif 'query-compute-apps' in cmd_str:
                return ""
            elif 'cuda_peer_probe' in cmd_str:
                return "CUDA_PEER_PROBE: dev0->dev1=1 dev1->dev0=1"
            return ""

        mock_check_output.side_effect = check_output_router
        mock_run.return_value = Mock(returncode=0, stdout="pass", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            empty_model_dir = Path(tmpdir) / "empty_model"
            empty_model_dir.mkdir()
            with patch.object(nl, 'EXPECTED_GPU_UUIDS', {'GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584', 'GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175'}), \
                 patch.object(nl, 'MODEL_DIR', empty_model_dir):
                with self.assertRaisesRegex(RuntimeError, "model file missing"):
                    nl.check_current_state()

    @patch('subprocess.check_output')
    def test_seed_cache_success(self, mock_check_output):
        def check_output_router(cmd, **kwargs):
            cmd_str = ' '.join(str(x) for x in cmd)
            if 'docker inspect' in cmd_str:
                return "sha256:test_image_id"
            elif 'query-gpu' in cmd_str:
                return "GPU-1, 570.124.06\nGPU-2, 570.124.06"
            return ""

        mock_check_output.side_effect = check_output_router

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            blessed_dir = tmpdir / 'cache-blessed'
            blessed_dir.mkdir()
            tree_dir = blessed_dir / 'tree'
            (tree_dir / 'autotune').mkdir(parents=True)
            (tree_dir / 'autotune' / 'configs.json').write_text('{"tuned": true}')
            (tree_dir / 'triton').mkdir(parents=True)
            (tree_dir / 'triton' / 'kernel.bin').write_text('kernel_bytes')

            import json
            (blessed_dir / 'bless.json').write_text(json.dumps({
                "manifest_sha": "manifest123",
                "image_id": "sha256:test_image_id",
                "driver": "570.124.06",
                "gpus": ["GPU-1", "GPU-2"]
            }))

            run_dir = tmpdir / 'run_123'
            run_dir.mkdir()
            (run_dir / 'cache').mkdir()

            with patch.object(nl, 'BLESSED_CACHE_DIR', blessed_dir):
                ok = nl.seed_cache(run_dir, "manifest123", "my_image")
                self.assertTrue(ok)
                self.assertTrue((run_dir / 'cache' / 'autotune' / 'configs.json').exists())
                self.assertEqual((run_dir / 'cache' / 'autotune' / 'configs.json').read_text(), '{"tuned": true}')
                self.assertEqual((run_dir / 'cache' / 'triton' / 'kernel.bin').read_text(), 'kernel_bytes')

    @patch('subprocess.check_output')
    def test_seed_cache_mismatch_skips(self, mock_check_output):
        mock_check_output.return_value = "sha256:test_image_id"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            blessed_dir = tmpdir / 'cache-blessed'
            blessed_dir.mkdir()
            tree_dir = blessed_dir / 'tree'
            tree_dir.mkdir()
            (tree_dir / 'file.txt').write_text('data')

            import json
            (blessed_dir / 'bless.json').write_text(json.dumps({
                "manifest_sha": "manifest_orig",
                "image_id": "sha256:test_image_id",
                "driver": "570.124.06",
                "gpus": ["GPU-1", "GPU-2"]
            }))

            run_dir = tmpdir / 'run_123'
            run_dir.mkdir()
            (run_dir / 'cache').mkdir()

            with patch.object(nl, 'BLESSED_CACHE_DIR', blessed_dir):
                # Different manifest sha -> should return False and not copy
                ok = nl.seed_cache(run_dir, "different_manifest", "my_image")
                self.assertFalse(ok)
                self.assertFalse((run_dir / 'cache' / 'file.txt').exists())


if __name__ == '__main__':
    unittest.main()
