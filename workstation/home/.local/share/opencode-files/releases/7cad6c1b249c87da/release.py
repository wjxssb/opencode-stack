"""Build and verify immutable files-plugin releases, including executable modes.

Does not change configuration, the CLI selector, or any running service.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

EXECUTABLES = {'files.py'}


def inventory(source):
    return {p.name: {'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                     'mode': '0755' if p.name in EXECUTABLES else '0444'}
            for p in sorted(source.iterdir())
            if p.is_file() and p.name != 'manifest.json' and p.suffix in ('.py', '.js', '.mjs', '.md', '.json')}


def verify(release):
    # Bare relative paths make subprocess/bash resolve entrypoints via PATH
    # instead of the release directory, yielding misleading ENOENT failures.
    release = Path(os.path.abspath(release))
    manifest_path = release / 'manifest.json'
    if manifest_path.is_symlink() or not manifest_path.is_file() or stat.S_IMODE(manifest_path.stat().st_mode) != 0o444:
        raise ValueError('RELEASE_MANIFEST_INVALID')
    manifest = json.loads(manifest_path.read_text())
    entries = manifest.get('entries')
    if (not isinstance(entries, dict) or any(not isinstance(name,str) or Path(name).name != name or name in ('.','..','manifest.json') for name in entries)
            or not isinstance(manifest.get('effect'),str) or not isinstance(manifest.get('parser'),str)):
        raise ValueError('RELEASE_MANIFEST_INVALID')
    binding = {'entries': entries, 'effect': manifest['effect'], 'parser': manifest['parser']}
    if (hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest() != manifest.get('sha256')
            or manifest.get('files') != {k:v.get('sha256') for k,v in entries.items() if isinstance(v,dict)}):
        raise ValueError('RELEASE_MANIFEST_DIGEST_MISMATCH')
    if release.name != manifest['sha256'][:16]:
        raise ValueError('RELEASE_IDENTITY_MISMATCH')
    if release.is_symlink() or not release.is_dir() or stat.S_IMODE(release.stat().st_mode) != 0o555:
        raise ValueError('RELEASE_DIRECTORY_INVALID')
    if {p.name for p in release.iterdir()} != set(entries) | {'manifest.json','node_modules'}:
        raise ValueError('RELEASE_UNEXPECTED_CONTENT')
    node_modules = release / 'node_modules'
    if (node_modules.is_symlink() or not node_modules.is_dir() or stat.S_IMODE(node_modules.stat().st_mode) != 0o555
            or {p.name for p in node_modules.iterdir()} != {'effect'}):
        raise ValueError('RELEASE_DEPENDENCY_LAYOUT_INVALID')
    effect = node_modules / 'effect'
    if not effect.is_symlink() or os.readlink(effect) != manifest['effect'] or not effect.is_dir():
        raise ValueError('RELEASE_DEPENDENCY_LINK_INVALID')
    for name, expected in entries.items():
        p = release / name
        if p.is_symlink() or not p.is_file():
            raise ValueError('RELEASE_FILE_INVALID: ' + name)
        if hashlib.sha256(p.read_bytes()).hexdigest() != expected['sha256']:
            raise ValueError('RELEASE_BYTES_MISMATCH: ' + name)
        if stat.S_IMODE(p.stat().st_mode) != int(expected['mode'], 8):
            raise ValueError('RELEASE_MODE_MISMATCH: ' + name + ' expected ' + expected['mode'])
    for name in EXECUTABLES:
        if name not in manifest['entries'] or not os.access(release / name, os.X_OK):
            raise ValueError('RELEASE_ENTRYPOINT_NOT_EXECUTABLE: ' + name)
    return manifest


def smoke(release):
    """Run installed entrypoints directly, never via python (which masks lost +x)."""
    verify(release)
    with tempfile.TemporaryDirectory(prefix='ocfiles-release-') as temp:
        home = Path(temp)
        env = {**os.environ, 'HOME': str(home), 'OPENCODE_FILES_BOUND_HOME': str(home)}
        env.pop('OPENCODE_AGENT_SCRATCH', None)
        result = subprocess.run([str(release / 'files.py'), '--home', temp, 'new', 'installed-smoke'], env=env,
                                capture_output=True, text=True, check=True, timeout=30)
        package = Path(json.loads(result.stdout)['directory'])
        assert all((package / name).is_dir() for name in ('source', 'ops', 'logs', 'evidence', 'backups', 'build', 'tmp', 'deliverables'))
        # The bound HOME refuses an alternate controller home before any mutation.
        result = subprocess.run([str(release / 'files.py'), '--home', str(home / 'elsewhere'), 'status'], env=env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode != 0 and not (home / 'elsewhere').exists()
    return {'status': 'PASS_INSTALLED_ENTRYPOINTS', 'fixture_removed': not home.exists()}


def build(source, destination, effect, parser):
    source = source.resolve()
    # Refuse bad input before reserving an immutable release name.
    effect, parser = effect.resolve(), parser.resolve()
    if not effect.is_dir() or not parser.is_file():
        raise ValueError('RELEASE_DEPENDENCY_INPUT_INVALID')
    entries = inventory(source)
    binding = {'entries': entries, 'effect': str(effect.resolve()), 'parser': str(parser.resolve())}
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    release = destination.resolve() / digest[:16]
    if release.exists():
        verify(release)
        raise FileExistsError('Immutable release already exists; verify it instead: ' + str(release))
    release.mkdir(parents=True)
    for name, record in entries.items():
        shutil.copyfile(source / name, release / name)
        (release / name).chmod(int(record['mode'], 8))
    (release / 'node_modules').mkdir()
    (release / 'node_modules/effect').symlink_to(effect.resolve(), target_is_directory=True)
    manifest = {**binding, 'files': {k: v['sha256'] for k, v in entries.items()},
                'sha256': digest, 'source': str(source), 'contract': 2, 'native_core': 'unchanged',
                'packaging_contract': 'content-and-mode/v1'}
    (release / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    (release / 'manifest.json').chmod(0o444)
    (release / 'node_modules').chmod(0o555)
    release.chmod(0o555)
    verify(release)
    return release


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='command', required=True)
    p = sub.add_parser('build')
    for name in ('source', 'destination', 'effect', 'parser'):
        p.add_argument('--' + name, type=Path, required=True)
    p = sub.add_parser('verify'); p.add_argument('release', type=Path)
    p = sub.add_parser('smoke'); p.add_argument('release', type=Path)
    args = ap.parse_args()
    if args.command == 'build':
        output = {'release': str(build(args.source, args.destination, args.effect, args.parser))}
    elif args.command == 'verify':
        output = {'status': 'PASS_BYTES_AND_MODES', 'sha256': verify(args.release)['sha256']}
    else:
        output = smoke(args.release)
    print(json.dumps(output))
