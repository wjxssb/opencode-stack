#!/usr/bin/env python3
"""Compile one reviewed selective candidate without modifying any installed state.

The review JSON must contain exact changed paths under ``allowlist``. The full
candidate inventory is frozen before compiling. Models come only from the
tracked snapshot; the pinned installed Web archive and Neovim input are reused.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import native_release as h

TASK = Path(__file__).resolve().parents[1]
SOURCE = TASK / 'core'
NVIM = Path('/home/frank/opencode-nvim-20261015/build-inputs/neovim/stage/nvim-linux-x86_64')
WEB = Path('/home/frank/opencode-nvim-20261015/build-inputs')
GENERATOR = Path('/home/frank/opencode-nvim-20261015/ops/build_v11.py')
REUSE = GENERATOR.with_name('app-assets-reuse.mjs')
COMPILER = Path('/home/frank/.bun/bin/bun')


def parent_proof(parent):
    base = (Path.home() / '.local/share/opencode-runtime/current').resolve(strict=True)
    assert str(base) == parent['currentRelease'], 'INSTALLED_PARENT_RELEASE_CHANGED'
    assert h.sha(base / 'source-binding.json') == parent['sourceBindingSHA256'], 'PARENT_BINDING_CHANGED'
    assert h.sha(base / 'libexec/opencode') == parent['currentBinarySHA256'], 'PARENT_BINARY_CHANGED'
    binding = json.loads((base / 'source-binding.json').read_text())
    # Legacy .27/.28 never produced their referenced inventories. Do not fabricate it.
    assert parent['legacyInventoryStatus'] == 'NOT_PROVEN_MISSING'
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=SOURCE,text=True).strip() == parent['candidateGitHEAD']
    old = Path(parent['currentSourceRoot'])
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=old,text=True).strip() == parent['integrationCommit']
    subprocess.run(['git','diff','--quiet','HEAD'],cwd=old,check=True)
    record = {'files': h.source_inventory(TASK / 'build-inputs/base-core'),
              'basis': 'git archive of integrated maintained commit; NOT historical binary source closure'}
    return binding, record


def closure():
    result = h.additional_inputs(SOURCE, COMPILER)
    result['baseArchive'] = h.file_record(TASK / 'build-inputs/base-core.tar')
    links = {}
    for directory, dirs, names in os.walk(SOURCE, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name != '.git')
        for name in sorted(dirs + names):
            p = Path(directory) / name
            if not p.is_symlink(): continue
            links[p.relative_to(SOURCE).as_posix()] = {'target': os.readlink(p), 'resolved': str(p.resolve(strict=True))}
    # All external dependency bytes are frozen, including the retained Bun store.
    store = (SOURCE / 'node_modules/.bun').resolve(strict=True)
    result['dependencyStore'] = {'root': str(store), 'files': h.source_inventory(store, set())}
    result['workspaceSymlinks'] = links
    result['neovimRuntime'] = {'root': str(NVIM), 'files': h.source_inventory(NVIM, set())}
    result['neovimProvenance'] = {str(p): h.file_record(p) for p in [
        NVIM.parent.parent / 'runtime-receipt.json', NVIM.parent.parent / 'nvim-linux-x86_64.tar.gz']}
    result['webArchive'] = {'root': str(WEB / 'web-dist'),
        'manifest': h.file_record(WEB / 'web-input.private.json'), 'files': h.source_inventory(WEB / 'web-dist', set())}
    result['operators'] = {str(p): h.file_record(p) for p in [Path(__file__).resolve(), GENERATOR, REUSE, Path(h.__file__)]}
    result['modelSnapshot'] = {'path': 'packages/core/src/models-dev/snapshot.txt',
        **h.file_record(SOURCE / 'packages/core/src/models-dev/snapshot.txt'), 'networkFetch': False}
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--review', type=Path, required=True)
    ap.add_argument('--output', type=Path, default=TASK / 'build/native-v1')
    ap.add_argument('--version', default='2.0.22+local.selective.20261016.1')
    args = ap.parse_args()
    review_path = args.review.resolve(strict=True)
    review = json.loads(review_path.read_text())
    assert review['status'] == 'PASS_REVIEWED_EXACT_SOURCE_DELTA', 'REVIEW_REQUIRED'
    allowlist = sorted(review['allowlist'])
    assert len(set(allowlist)) == len(allowlist), 'DUPLICATE_REVIEW_PATH'
    parent_path = TASK / 'evidence/source-parent.json'
    parent = json.loads(parent_path.read_text())
    binding, record = parent_proof(parent)
    before = h.source_inventory(SOURCE)
    delta = sorted(k for k in before.keys() | record['files'].keys() if before.get(k) != record['files'].get(k))
    assert delta == allowlist, {'unexpected': sorted(set(delta) - set(allowlist)),
        'missing': sorted(set(allowlist) - set(delta))}
    if 'files' in review:
        assert review['files'] == {k: before.get(k) for k in delta}, 'REVIEWED_SOURCE_BYTES_CHANGED'
    output = args.output.resolve()
    assert output.is_relative_to(TASK / 'build'), 'PRIVATE_BUILD_OUTPUT_REQUIRED'
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    additional = closure()
    digest = hashlib.sha256(h.canonical(before)).hexdigest()
    h.private_json(output / 'source-before.json', {'root': str(SOURCE), 'digest': digest,
        'files': before, 'additionalInputs': additional, 'delta': delta})
    review_sha, parent_sha = h.sha(review_path), h.sha(parent_path)
    spec = importlib.util.spec_from_file_location('reuse', GENERATOR)
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    recipe = generator.recipe(SOURCE, output)
    recipe_sha = h.sha(recipe)
    home = output / 'home'
    home.mkdir(mode=0o700)
    env = dict(HOME=str(home), PATH=str(SOURCE / 'node_modules/.bin') + ':/home/frank/.bun/bin:/usr/bin:/bin',
        LANG='C.UTF-8', NODE_OPTIONS='--experimental-strip-types', GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_GLOBAL='/dev/null', OPENCODE_CHANNEL='latest', OPENCODE_VERSION=args.version,
        OPENCODE_BUILD='mcp-optimization-' + digest[:16], OPENCODE_NVIM_RUNTIME_ROOT=str(NVIM),
        WEB_ARCHIVE_RECEIPT=str(output / 'web-archive.json'), OPENCODE_DISABLE_MODELS_FETCH='1',
        OPENCODE_DISABLE_AUTOUPDATE='1')
    # No BUN_COMPILE_RELEASE, credentials, or inherited updater configuration.
    command = [str(COMPILER), 'run', str(recipe), '--single', '--skip-install', '--outdir=' + str(output / 'artifacts')]
    started = time.monotonic()
    with (output / 'build.log').open('xb') as stream:
        result = subprocess.run(command, cwd=output, env=env, stdout=stream, stderr=subprocess.STDOUT)
    after = h.source_inventory(SOURCE)
    additional_after = closure()
    unchanged = before == after and additional == additional_after and recipe_sha == h.sha(recipe)
    h.private_json(output / 'source-after.json', {'unchanged': unchanged, 'buildExitCode': result.returncode,
        'changedFiles': sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k)),
        'additionalInputsUnchanged': additional == additional_after})
    assert unchanged, 'SOURCE_OR_EXTERNAL_BUILD_INPUT_DRIFT'
    assert h.sha(review_path) == review_sha and h.sha(parent_path) == parent_sha, 'REVIEW_OR_PARENT_CHANGED'
    parent_proof(parent)
    result.check_returncode()
    binary = output / 'artifacts/cli-linux-x64/bin/opencode'
    web = json.loads((output / 'web-archive.json').read_text())
    legacy_web_path = Path(binding['sourceInventory']).parent / 'web-archive.json'
    expected_web = binding.get('webArchive') or json.loads(legacy_web_path.read_text())
    assert web == expected_web, 'UNRELATED_EMBEDDED_WEB_ARCHIVE_CHANGED'
    frozen = {'schema': 'opencode.ssh.native-build/v2', 'status': 'PASS_FROZEN_BUILD',
        'binary': str(binary), 'sourceDigest': digest, 'sourceInventory': str(output / 'source-before.json'),
        'sourceRoot': str(SOURCE), 'baseCommit': parent['integrationCommit'], 'candidateGitHEAD': parent['candidateGitHEAD'], 'core': {'binary_sha256': h.sha(binary), 'source_commit': env['OPENCODE_BUILD'],
            'version': env['OPENCODE_VERSION'], 'compiled_channel': 'latest'},
        'installedBase': {'host': 'frank', 'release': parent['currentRelease'],
            'sourceDigest': parent['currentSourceDigest'], 'binarySHA256': parent['currentBinarySHA256']},
        'sourceParent': {'role': 'verified_installed_binary_parent', 'installed': True,
            'sourceRoot': parent['currentSourceRoot'], 'sourceDigest': parent['currentSourceDigest'],
            'legacySourceInventory': 'NOT_PROVEN_MISSING', 'baseCommit': parent['baseCommit'], 'integratedMaintainedCommit': parent['integrationCommit'],
            'qualification': 'verified live ELF and base commit; historical full build closure NOT_PROVEN',
            'binarySHA256': parent['currentBinarySHA256'], 'release': parent['currentRelease']},
        'webArchive': web, 'webParentComparison': {'basis': 'legacy build sidecar; parent binary full source closure NOT_PROVEN', 'path': str(legacy_web_path), 'sha256': h.sha(legacy_web_path)}, 'additionalInputsSha256': hashlib.sha256(h.canonical(additional)).hexdigest(),
        'reviewedDelta': delta, 'reviewSHA256': review_sha, 'recipeSHA256': recipe_sha,
        'command': command, 'elapsedSeconds': round(time.monotonic() - started, 3),
        'activation': 'NOT_PERFORMED', 'behavioralQualification': 'NOT_PROVEN'}
    h.private_json(output / 'binding.json', frozen)
    print(json.dumps({'status': frozen['status'], 'binding': str(output / 'binding.json'),
        'binary': str(binary), 'sha256': frozen['core']['binary_sha256'], 'files': delta}))


if __name__ == '__main__':
    main()
