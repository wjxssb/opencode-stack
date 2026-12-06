import os
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from release import build, verify, smoke


class ReleaseTests(unittest.TestCase):
    def test_missing_dependency_does_not_create_release(self):
        with tempfile.TemporaryDirectory(prefix='ocfiles-package-invalid-') as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, 'RELEASE_DEPENDENCY_INPUT_INVALID'):
                build(Path(__file__).parent, root / 'releases', root / 'missing-effect', root / 'missing-parser')
            self.assertFalse((root / 'releases').exists())

    def test_installed_entrypoints_and_mode_regression(self):
        with tempfile.TemporaryDirectory(prefix='ocfiles-package-') as temp:
            destination = Path(temp)
            # Package permission checks need real entrypoints, not a live
            # content-hashed plugin dependency that can disappear on upgrade.
            effect = destination / 'effect-fixture'
            effect.mkdir()
            parser = destination / 'parser-fixture.cjs'
            parser.write_text('module.exports = {}\n')
            release = build(Path(__file__).parent, destination, effect, parser)
            self.assertEqual(smoke(release)['status'], 'PASS_INSTALLED_ENTRYPOINTS')
            with tempfile.TemporaryDirectory(prefix='ocfiles-relative-') as temp:
                relative = os.path.relpath(release, temp)
                result = subprocess.run(  # noqa: S603 - fixed local interpreter and args
                    ['python3', '-B', str(Path(__file__).parent / 'release.py'), 'smoke', relative],
                    cwd=temp, capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('PASS_INSTALLED_ENTRYPOINTS', result.stdout)
            entrypoint = release / 'files.py'
            entrypoint.chmod(0o444)
            with self.assertRaisesRegex(ValueError, 'RELEASE_MODE_MISMATCH: files.py'):
                verify(release)
            with self.assertRaises(PermissionError):
                subprocess.run([str(entrypoint), '--help'], check=True, capture_output=True)
            entrypoint.chmod(0o755)
            self.assertTrue(os.access(entrypoint, os.X_OK))
            # An unlisted Python module can shadow a standard library import.
            release.chmod(0o755); extra=release/'argparse.py';extra.write_text('# owned mutation\n');release.chmod(0o555)
            with self.assertRaisesRegex(ValueError, 'RELEASE_UNEXPECTED_CONTENT'):verify(release)
            release.chmod(0o755);extra.unlink();release.chmod(0o555)
            modules=release/'node_modules';effect=modules/'effect';original=os.readlink(effect)
            modules.chmod(0o755);effect.unlink();effect.symlink_to('/tmp');modules.chmod(0o555)
            with self.assertRaisesRegex(ValueError, 'RELEASE_DEPENDENCY_LINK_INVALID'):verify(release)
            modules.chmod(0o755);effect.unlink();effect.symlink_to(original);modules.chmod(0o555)
            manifest=release/'manifest.json';manifest.chmod(0o644)
            data=json.loads(manifest.read_text());data['entries']['files.py']['sha256']='0'*64
            manifest.write_text(json.dumps(data));manifest.chmod(0o444)
            with self.assertRaisesRegex(ValueError, 'RELEASE_MANIFEST_DIGEST_MISMATCH'):verify(release)
            for p in [release / 'node_modules', release]: p.chmod(0o755)


if __name__ == '__main__': unittest.main()
