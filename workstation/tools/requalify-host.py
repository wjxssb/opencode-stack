#!/usr/bin/env python3
"""Qualify this machine's Python, Node and their libraries for the OpenCode code helper.

  python3 -I tools/requalify-host.py [--check]

The launcher (libexec/owner_environment.py) starts OpenCode only when the release's code-helper/manifest.local.json
names this host's exact /usr/bin/python3.12 and Node (sha256), and the core verifies the same pins plus the ELF
libraries behind them (libc, libstdc++, libz, ...) before scope and code queries. Those pins describe the machine the
snapshot was taken on. On another machine, or after an Ubuntu update of python3.12 or libc6, they differ and OpenCode
exits with "observer policy could not be verified".

The release itself is never edited (its inventory is verified when it is deployed over SSH). Instead, when the pins
differ, this writes a copy of the code helper with this host's pins to
~/.local/state/opencode-code-helper/<release>/manifest.json and points OPENCODE_OWNER_CODE_MANIFEST at it through
~/.config/environment.d/60-opencode-code-helper.conf (read at login) and the running systemd user manager.
When the pins match, it removes that override. Run it again after installing a new core release on this machine.
--check only reports.
"""
import argparse, hashlib, json, os, re, shutil, subprocess, sys
from pathlib import Path

HOME = Path.home()
CURRENT = HOME / '.local/share/opencode-runtime/current'
STATE = HOME / '.local/state/opencode-code-helper'
ENV_FILE = HOME / '.config/environment.d/60-opencode-code-helper.conf'


def sha(path):
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def probe(python_path, node_path):
    """Same inventory the SSH host-pin tool records: the two executables and every library ldd resolves for them."""
    out = {'external_files': {}}
    for name, exe in (('python', python_path), ('node', node_path)):
        p = Path(exe).resolve(strict=True)
        deps = subprocess.check_output(['ldd', str(p)], text=True, stderr=subprocess.STDOUT, timeout=15)
        if 'not found' in deps:
            raise SystemExit(f'{p}: a library is missing:\n{deps}')
        for lib in re.findall(r'(?:=>\s+|^\s*)(/[^\s]+)', deps, re.M):
            lib = Path(lib).resolve(strict=True)
            out['external_files'][str(lib)] = sha(lib)
        version = subprocess.check_output([str(p), '--version'], text=True, timeout=10).strip()
        out[name] = {'path': str(p), 'sha256': sha(p), 'version': version}
    return out


def user_env(*args):
    if shutil.which('systemctl'):
        subprocess.run(['systemctl', '--user', *args], check=False, stderr=subprocess.DEVNULL)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()

    release = CURRENT.resolve(strict=True)
    helper = release / 'code-helper'
    base = json.loads((helper / 'manifest.local.json').read_text())
    host = probe(base['python']['path'], base['node']['path'])
    want = {k: base[k] for k in ('python', 'node', 'external_files')}
    diff = [k for k in ('python', 'node') if want[k]['sha256'] != host[k]['sha256']]
    diff += [lib for lib in sorted(set(want['external_files']) | set(host['external_files']))
             if want['external_files'].get(lib) != host['external_files'].get(lib)]
    target = STATE / release.name / 'manifest.json'

    if not diff:
        print(f'this host matches the code helper pins of {release.name}; nothing to do')
        if not a.check and ENV_FILE.exists():
            ENV_FILE.unlink()
            user_env('unset-environment', 'OPENCODE_OWNER_CODE_MANIFEST')
            print(f'removed the override {ENV_FILE}')
        return 0
    if target.exists() and ENV_FILE.exists() and str(target) in ENV_FILE.read_text():
        have = json.loads(target.read_text())
        if all(have[k] == host[k] for k in ('python', 'node', 'external_files')):
            print(f'this host uses its own qualified pins: {target} (OPENCODE_OWNER_CODE_MANIFEST via {ENV_FILE})')
            return 0
    print(f'this host differs from the pins in {release.name}/code-helper/manifest.local.json:')
    for d in diff:
        print('  ', d)
    if a.check:
        print('run without --check to qualify this host')
        return 1

    # copy the helper files the manifest lists (byte for byte, verified) and write this host's manifest beside them
    root = target.parent
    tmp = root.with_name(root.name + '.tmp')
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True, mode=0o700)
    for rel, digest in base['files'].items():
        src, dst = helper / rel, tmp / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        if sha(dst) != digest:
            raise SystemExit(f'helper file does not match its manifest: {rel}')
        os.chmod(dst, os.stat(src).st_mode & 0o755)
    ts = helper / base['typescript']
    if ts.exists() and not (tmp / base['typescript']).exists():
        shutil.copytree(ts, tmp / base['typescript'], symlinks=True)
    manifest = dict(base)
    manifest.update({k: host[k] for k in ('python', 'node', 'external_files')})
    manifest['host_generation'] = 'requalified:' + os.uname().nodename
    (tmp / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, indent=1) + '\n')
    os.chmod(tmp / 'manifest.json', 0o644)
    if root.exists():
        shutil.rmtree(root)
    os.replace(tmp, root)

    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text('# written by opencode-setup/tools/requalify-host.py: this host\'s pins for the OpenCode code helper\n'
                        f'OPENCODE_OWNER_CODE_MANIFEST={target}\n')
    user_env('set-environment', f'OPENCODE_OWNER_CODE_MANIFEST={target}')
    print(f'wrote {target}\nand {ENV_FILE}; log out and back in (or export OPENCODE_OWNER_CODE_MANIFEST={target}) '
          'before starting OpenCode')
    return 0


if __name__ == '__main__':
    sys.exit(main())
