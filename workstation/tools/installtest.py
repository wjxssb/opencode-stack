"""Test fixtures for tools/install.py: a small synthetic snapshot repository and helpers to run the installer on it.

The fixture is a copy of the installer (taken from any tools directory, so earlier versions can be exercised with the
same scenarios) next to a manifest with directories, git and pack files, duplicate content, a hard link, symlinks,
an omitted placeholder directory and an opencode.jsonc that names secrets, plus one zstd pack. Nothing here touches
the real home directory: every run gets HOME pointed into the fixture.
"""
import gzip, hashlib, io, json, os, shutil, stat, subprocess, sys, tarfile, time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
INSTALLER_FILES = ('install.py', 'ocsetup.py', 'safetree.py')
MT = 1_700_000_000_123_456_789


def sha(b):
    return hashlib.sha256(b).hexdigest()


def blob(seed, size):
    out, h = bytearray(), hashlib.sha256(seed.encode()).digest()
    while len(out) < size:
        h = hashlib.sha256(h).digest()
        out += h
    return bytes(out[:size])


def default_entries(bulk=0, bulk_kind='git'):
    """(rows, git_bytes, pack_bytes). Paths are relative to the home directory."""
    rows, git, pack = [], {}, {}

    def d(p, m=0o755):
        rows.append({'p': p, 't': 'd', 'm': m, 'mt': MT})

    def f(p, data, kind, m=0o644):
        rows.append({'p': p, 't': 'f', 'm': m, 'mt': MT + len(p), 'z': len(data), 'h': sha(data), 'k': kind})
        (git if kind == 'git' else pack)[p] = data

    d('app'); d('app/bin'); d('app/lib'); d('app/lib/deep'); d('app/lib/deep/er', 0o700)
    d('.config/opencode', 0o700)
    f('app/README.md', b'fixture readme\n', 'git')
    f('app/bin/tool', b'#!/bin/sh\necho fixture\n', 'git', 0o755)
    f('.config/opencode/opencode.jsonc',
      b'{"provider": {"key": "{file:~/.config/opencode/secrets/key}"},\n'
      b' "gateway": "{file:~/.local/state/opencode-code-intelligence/gateway.token}"}\n', 'git', 0o600)
    data = blob('data', 300_000)
    f('app/lib/data.bin', data, 'pack')
    f('app/lib/copy.bin', data, 'pack', 0o600)          # same content as data.bin, another inode
    f('app/lib/deep/er/blob', blob('blob', 70_000), 'pack')
    f('app/lib/empty', b'', 'pack')
    rows.append({'p': 'app/lib/hard.bin', 't': 'h', 'm': 0o644, 'mt': MT, 'z': len(data), 'h': sha(data),
                 'k': 'pack', 'l': 'app/lib/data.bin'})
    rows.append({'p': 'app/current', 't': 'l', 'm': 0o777, 'mt': MT, 'l': 'lib'})
    rows.append({'p': 'app/bin/abs', 't': 'l', 'm': 0o777, 'mt': MT, 'l': '/nonexistent/fixture-target'})
    for k in range(bulk):
        dd = f'bulk/d{k // 50:03d}'
        if k % 50 == 0:
            if k == 0:
                d('bulk')
            d(dd)
        f(f'{dd}/f{k:05d}', blob(f'bulk{k}', 64 + k % 700), bulk_kind)
    return rows, git, pack


def build(base, tools=TOOLS, bulk=0, bulk_kind='git', home=None, entries=None, docker_image=None):
    """Create base/{repo,packs,target,outside}. Returns a dict of paths and the rows. `docker_image` (bytes) adds an
    image blob to the pack and a manifest/docker.json naming it."""
    base = Path(base)
    repo, packs, target, outside = base / 'repo', base / 'packs', base / 'target', base / 'outside'
    for p in (repo / 'tools', repo / 'manifest/index', repo / 'home', packs, outside):
        p.mkdir(parents=True, exist_ok=True)
    for name in INSTALLER_FILES:
        if (Path(tools) / name).exists():
            shutil.copy2(Path(tools) / name, repo / 'tools' / name)
    rows, git, pack = entries or default_entries(bulk, bulk_kind)
    for p, data in git.items():
        dst = repo / 'home' / p
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    raw = io.BytesIO()
    blobs = {}
    for data in pack.values():
        blobs[sha(data)] = data
    if docker_image is not None:
        blobs[sha(docker_image)] = docker_image
        (repo / 'manifest/docker.json').write_text(json.dumps({
            'images': [{'id': 'sha256:' + '0' * 64, 'blob': sha(docker_image)}], 'networks': [], 'volumes': [],
            'containers': []}))
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.USTAR_FORMAT) as tar:
        for h, data in sorted(blobs.items()):
            ti = tarfile.TarInfo(f'blobs/{h}')
            ti.size, ti.mtime = len(data), 0
            tar.addfile(ti, io.BytesIO(data))
    packs_meta = []
    if blobs:
        pack_path = packs / 'pack-0.tar.zst'
        z = subprocess.run(['zstd', '-q', '-c', '-3'], input=raw.getvalue(), stdout=subprocess.PIPE, check=True)
        pack_path.write_bytes(z.stdout)
        packs_meta.append({'name': pack_path.name, 'size': len(z.stdout), 'sha256': sha(z.stdout),
                           'release': 'fixture', 'blobs': sorted(blobs)})
    index = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=index, mtime=0) as gz:
        for r in rows:
            gz.write((json.dumps(r, sort_keys=True) + '\n').encode())
    (repo / 'manifest/index/fixture.jsonl.gz').write_bytes(index.getvalue())
    home = home or str(base / 'no-such-home')
    (repo / 'manifest/snapshot.json').write_text(json.dumps({
        'tag': 'fixture', 'host': 'fixture', 'created_at': '2026-10-29T00:00:00+00:00', 'home': home,
        'uid': os.getuid(), 'repo': 'fixture/none', 'core': {'version': 'fixture'}}))
    (repo / 'manifest/components.json').write_text(json.dumps({'home': home, 'secrets': [], 'state': []}))
    (repo / 'manifest/packs.json').write_text(json.dumps({'packs': packs_meta}))
    (repo / 'manifest/omitted.json').write_text(json.dumps(
        [{'p': '.config/opencode/secrets', 'why': 'secret', 't': 'd', 'm': 0o700, 'c': 'fixture'}]))
    return {'base': base, 'repo': repo, 'packs': packs, 'target': target, 'outside': outside, 'rows': rows,
            'home': base / 'fake-home'}


def env_for(fx, extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
    fx['home'].mkdir(exist_ok=True)
    env['HOME'] = str(fx['home'])
    env.update(extra or {})
    return env


def installer_cmd(fx, *args):
    return [sys.executable, '-I', str(fx['repo'] / 'tools/install.py'), '--target-root', str(fx['target']),
            '--packs', str(fx['packs']), *args]


def run_installer(fx, *args, timeout=600, env=None):
    return subprocess.run(installer_cmd(fx, *args), capture_output=True, text=True, timeout=timeout,
                          env=env or env_for(fx))


def snapshot_tree(root, skip_state=True):
    """{rel: (kind, mode, size, sha256 or link target, ino)} without following symlinks."""
    out, root = {}, str(root)
    if not os.path.lexists(root):
        return out
    for cur, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(cur, name)
            rel = os.path.relpath(p, root)
            if skip_state and (rel == '.local/state/opencode-setup' or rel.startswith('.local/state/opencode-setup/')):
                continue
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ('l', 0, 0, os.readlink(p), st.st_ino)
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ('d', stat.S_IMODE(st.st_mode), 0, '', st.st_ino)
            elif stat.S_ISREG(st.st_mode):
                try:
                    digest = sha(Path(p).read_bytes())
                except PermissionError:
                    digest = '?'
                out[rel] = ('f', stat.S_IMODE(st.st_mode), st.st_size, digest, st.st_ino)
            else:
                out[rel] = ('o', stat.S_IMODE(st.st_mode), 0, '', st.st_ino)
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(cur, d))]
    return out


def outside_state(path):
    """Everything below `path` including mtimes: any write there shows up as a difference."""
    out = {}
    for rel, v in snapshot_tree(path, skip_state=False).items():
        st = os.lstat(os.path.join(path, rel))
        out[rel] = v + (st.st_mtime_ns, st.st_nlink)
    st = os.lstat(path)
    out['.'] = (stat.S_IMODE(st.st_mode), st.st_mtime_ns)
    return out


def temp_leftovers(root):
    return sorted(rel for rel in snapshot_tree(root, skip_state=False)
                  if os.path.basename(rel).startswith('.opencode-setup-') or '.download-' in rel)


def journal_files(root):
    d = Path(root) / '.local/state/opencode-setup'
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def wait_for(pred, timeout=30.0, step=0.005):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


# ---------------------------------------------------------------- race laboratory
# A scenario runs the installer of a fixture in its own process with os-level wrappers around every call that
# creates, renames, links or changes an entry. The first call that matches the scenario fires an attack (done with
# the unwrapped functions) right before the real call, i.e. exactly between the installer's check and its write. The
# wrappers only look at the call, never at the installer's code, so the same scenario runs against any version.

SCENARIOS = {
    # a directory the installer is filling is swapped for a symlink to a directory outside the target
    'swap-dir-symlink': {'kinds': ('create', 'mkdir', 'symlink', 'link', 'rename'), 'inside': 'app/lib',
                         'attack': 'symlink-swap'},
    # the same, but the directory itself is moved outside the target and the symlink points at it
    'move-dir-out': {'kinds': ('create', 'mkdir', 'symlink', 'link', 'rename'), 'inside': 'app/lib',
                     'attack': 'move-out'},
    # the same move, fired at the first file created there (openat2 makes that creation fail outright)
    'move-dir-out-file': {'kinds': ('create',), 'inside': 'app/lib', 'attack': 'move-out'},
    # an ancestor two levels up is swapped while a deep file is written
    'swap-ancestor-symlink': {'kinds': ('create',), 'inside': 'app/lib/deep/er', 'swap': 'app/lib',
                              'attack': 'symlink-swap'},
    # a file is replaced by a symlink to an outside file right before its mode/mtime are set
    'swap-file-before-chmod': {'kinds': ('chmod', 'utime'), 'parent': 'app/bin', 'file': 'app/bin/tool',
                               'attack': 'file-to-symlink'},
    # a directory is replaced by a symlink to an outside directory right before its mode/mtime are set
    'swap-dir-before-chmod': {'kinds': ('chmod', 'utime'), 'exact': 'app/lib/deep/er', 'attack': 'symlink-swap'},
    # the same swap, fired at the first file written there rather than the first subdirectory
    'swap-dir-symlink-file': {'kinds': ('create',), 'inside': 'app/lib', 'attack': 'symlink-swap'},
    # A directory is swapped immediately before its final mode update; its preimage must be restored and
    # the transaction stops, before the final verify.
    'swap-dir-at-final-mode': {'kinds': ('chmod',), 'exact': 'app/lib/deep/er', 'skip': 1, 'attack': 'symlink-swap',
                               'expect': 3},
    # the directory a placeholder secret goes to is swapped for a symlink to a directory holding a real secret
    'swap-secret-dir': {'kinds': ('create',), 'inside': '.config/opencode/secrets', 'attack': 'symlink-swap'},
    # ... or to an empty directory, where the placeholder would be created
    'swap-secret-dir-create': {'kinds': ('create',), 'inside': '.config/opencode/secrets', 'attack': 'symlink-swap',
                               'decoy': 'decoy-empty'},
    # the directory of a hard link is swapped right before the link is made
    'swap-link-dir': {'kinds': ('link',), 'inside': 'app/lib', 'attack': 'symlink-swap'},
}


def prepare_outside(outside):
    """Things an attacker would like the installer to overwrite, chmod or create entries in."""
    decoy = Path(outside) / 'decoy'
    decoy.mkdir(parents=True, exist_ok=True)
    for name, data in (('data.bin', b'outside data, not the snapshot\n'), ('precious', b'keep me\n'),
                       ('key', b'real outside secret\n')):
        (decoy / name).write_bytes(data)
        (decoy / name).chmod(0o600)
    (decoy / 'deep/er').mkdir(parents=True, exist_ok=True)   # mirrors the target, so deep writes can land
    (Path(outside) / 'decoy-empty').mkdir(exist_ok=True)
    os.chmod(decoy, 0o750)
    secret = Path(outside) / 'secret'
    secret.write_bytes(b'outside secret\n')
    secret.chmod(0o600)
    os.utime(secret, ns=(MT, MT))
    for p in (decoy / 'deep/er', decoy / 'deep', decoy, Path(outside) / 'decoy-empty'):
        os.utime(p, ns=(MT, MT))


def outside_writes(fx, before, res):
    """Entries outside the target that differ from how the attack left them (or from `before` if it never fired)."""
    ref = {k: tuple(v) for k, v in res['outside_after_attack'].items()} if res.get('outside_after_attack') else before
    after = outside_state(fx['outside'])
    return sorted(k for k in set(ref) | set(after) if ref.get(k) != after.get(k))


def start_scenario(fx, name, args=(), extra=None):
    """Start scenario `name` (or a plain run with hooks when `name` is not in SCENARIOS) in a child process."""
    spec = dict(SCENARIOS.get(name, {}))
    spec.update(extra or {})
    tag = f'{name}-{time.monotonic_ns()}'
    spec.update({'scenario': name, 'repo': str(fx['repo']), 'target': str(fx['target']), 'packs': str(fx['packs']),
                 'outside': str(fx['outside']), 'args': list(args), 'result': str(fx['base'] / f'result-{tag}.json'),
                 'paused': str(fx['base'] / f'paused-{tag}'), 'resume': str(fx['base'] / f'resume-{tag}')})
    proc = subprocess.Popen([sys.executable, '-I', str(Path(__file__).resolve()), 'race', json.dumps(spec)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env_for(fx))
    return proc, spec


def finish_scenario(proc, spec, timeout=300):
    out, err = proc.communicate(timeout=timeout)
    try:
        res = json.loads(Path(spec['result']).read_text())
    except FileNotFoundError:
        res = {'exit': 'killed' if proc.returncode < 0 else proc.returncode, 'fired': None}
    res['returncode'], res['stdout'], res['stderr'] = proc.returncode, out, err
    return res


def run_scenario(fx, name, args=(), timeout=300, extra=None):
    """Run `name` against the fixture's installer in a child process; returns its result dict."""
    return finish_scenario(*start_scenario(fx, name, args, extra), timeout=timeout)


def release(spec):
    Path(spec['resume']).write_text('go')


def _race_child(spec):
    import builtins, io, signal
    real = {n: getattr(os, n) for n in ('open', 'mkdir', 'symlink', 'link', 'rename', 'replace', 'chmod', 'fchmod',
                                        'utime', 'readlink', 'write')}
    real_open, target, outside = builtins.open, spec['target'], spec['outside']
    state = {'fired': False, 'at': None, 'count': 0, 'moved_listing': None, 'outside_after_attack': None}

    def where(path, dir_fd=None):
        if isinstance(path, int):
            return real['readlink'](f'/proc/self/fd/{path}')
        path = os.fsdecode(os.fspath(path))
        if dir_fd is not None and not os.path.isabs(path):
            return os.path.join(real['readlink'](f'/proc/self/fd/{dir_fd}'), path)
        return os.path.abspath(path)

    def T(rel):
        return os.path.join(target, rel)

    def matches(kind, p):
        if kind not in spec.get('kinds', ()):
            return False
        if 'inside' in spec:
            return p.startswith(T(spec['inside']) + '/') and os.path.isdir(T(spec['inside'])) \
                and not os.path.islink(T(spec['inside']))
        if 'exact' in spec:
            return p == T(spec['exact']) and not os.path.islink(p)
        if 'parent' in spec:
            return os.path.dirname(p) == T(spec['parent'])
        return False

    def attack():
        kind = spec['attack']
        if kind == 'kill':
            os.kill(os.getpid(), signal.SIGKILL)
        if kind == 'enospc':
            raise OSError(28, 'No space left on device (injected)')
        if kind == 'pause':  # hold the installer here (lock taken, files half written) until the test releases it
            Path(spec['paused']).write_text(str(os.getpid()))
            wait_for(lambda: os.path.exists(spec['resume']), timeout=spec.get('pause_timeout', 120))
            return
        victim = T(spec.get('swap') or spec.get('inside') or spec.get('exact') or '')
        if kind == 'symlink-swap':
            real['rename'](victim, victim + '.moved-by-attacker')
            real['symlink'](os.path.join(outside, spec.get('decoy', 'decoy')), victim)
        elif kind == 'move-out':
            moved = os.path.join(outside, 'moved')
            real['rename'](victim, moved)
            real['symlink'](moved, victim)
            state['moved_listing'] = sorted(os.listdir(moved))
        elif kind == 'file-to-symlink':
            f = T(spec['file'])
            if os.path.lexists(f):
                real['rename'](f, f + '.moved-by-attacker')
            real['symlink'](os.path.join(outside, 'secret'), f)

    def gate(kind, p):
        if state['fired'] or 'attack' not in spec:
            return
        if spec['attack'] in ('kill', 'enospc', 'pause'):
            # count the operations on snapshot entries (not on the installer's lock, journal and state files)
            within = T(spec['within']) + '/' if spec.get('within') else target + '/'
            if kind not in spec.get('kinds', ()) or not p.startswith(within) or p.startswith(T('.local')):
                return
            state['count'] += 1
            if state['count'] < spec.get('nth', 1):
                return
        elif not matches(kind, p):
            return
        elif state['count'] < spec.get('skip', 0):
            state['count'] += 1
            return
        state['fired'], state['at'] = True, [kind, os.path.relpath(p, target)]
        attack()
        state['outside_after_attack'] = {k: list(v) for k, v in outside_state(outside).items()}

    def w_open(path, flags, mode=0o777, *, dir_fd=None):
        gate('create' if flags & os.O_CREAT else 'open', where(path, dir_fd))
        return real['open'](path, flags, mode, dir_fd=dir_fd)

    def w_builtin_open(file, mode='r', *a, **k):
        if isinstance(file, (str, bytes, os.PathLike)) and any(c in mode for c in 'wax+'):
            gate('create', where(file))
        return real_open(file, mode, *a, **k)

    def w_mkdir(path, mode=0o777, *, dir_fd=None):
        gate('mkdir', where(path, dir_fd))
        return real['mkdir'](path, mode, dir_fd=dir_fd)

    def w_symlink(src, dst, target_is_directory=False, *, dir_fd=None):
        gate('symlink', where(dst, dir_fd))
        return real['symlink'](src, dst, target_is_directory, dir_fd=dir_fd)

    def w_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        gate('link', where(dst, dst_dir_fd))
        return real['link'](src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    def w_rename(name):
        def f(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            gate('rename', where(dst, dst_dir_fd))
            return real[name](src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        return f

    def w_chmod(path, mode, *, dir_fd=None, follow_symlinks=True):
        gate('chmod', where(path, dir_fd))
        return real['chmod'](path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def w_fchmod(fd, mode):
        gate('chmod', where(fd))
        return real['fchmod'](fd, mode)

    def w_utime(path, times=None, *, ns=None, dir_fd=None, follow_symlinks=True):
        gate('utime', where(path, dir_fd))
        kw = {'dir_fd': dir_fd, 'follow_symlinks': follow_symlinks}
        return real['utime'](path, times, ns=ns, **kw) if ns is not None else real['utime'](path, times, **kw)

    os.open, os.mkdir, os.symlink, os.link = w_open, w_mkdir, w_symlink, w_link
    os.rename, os.replace, os.chmod, os.fchmod, os.utime = w_rename('rename'), w_rename('replace'), w_chmod, w_fchmod, w_utime
    builtins.open = io.open = w_builtin_open
    sys.path.insert(0, os.path.join(spec['repo'], 'tools'))
    # 'real': install into $HOME as a real install does (spec['target'] is then that home), not --target-root
    where_to = [] if spec.get('real') else ['--target-root', target, '--packs', spec['packs']]
    sys.argv = ['install.py', *where_to, *spec['args']]
    result = {'exit': 0}
    try:
        import install
        if spec.get('stamp'):
            install.STAMP = spec['stamp']
        if spec.get('run'):
            init = install.Installer.__init__

            def fixed_run(self, a):
                init(self, a)
                self.run = spec['run']
            install.Installer.__init__ = fixed_run
        sft = sys.modules.get('safetree')
        if sft is not None and hasattr(sft, 'openat2_beneath'):   # the new installer creates files with openat2
            real_openat2 = sft.openat2_beneath

            def w_openat2(dir_fd, path, flags, mode):
                gate('create', where(path, dir_fd))
                return real_openat2(dir_fd, path, flags, mode)
            sft.openat2_beneath = w_openat2
        if sft is not None and hasattr(sft, 'rename_noreplace'):  # ... and renames with renameat2
            real_rn = sft.rename_noreplace

            def w_rename_noreplace(src_dir_fd, src, dst_dir_fd, dst):
                gate('rename', where(dst, dst_dir_fd))
                return real_rn(src_dir_fd, src, dst_dir_fd, dst)
            sft.rename_noreplace = w_rename_noreplace
        if sft is not None and hasattr(sft.Tree, '_mutate'):
            real_mutate = sft.Tree._mutate
            def w_mutate(self, op, args, fds):
                if op in ('mkdir', 'symlink', 'link', 'rename', 'publish'):
                    name = args[1] if op in ('symlink', 'link', 'rename') else args[0]
                    fd = fds[1] if op in ('link', 'rename', 'publish') else fds[0]
                    gate('rename' if op == 'publish' else op, where(name, fd))
                if op == 'rename':
                    gate('rename', where(args[0], fds[0]))
                return real_mutate(self, op, args, fds)
            sft.Tree._mutate = w_mutate
            real_create = sft.Tree.create
            def w_create(self, parts, name, mode=0o600):
                gate('create', T('/'.join(parts + (name,))))
                return real_create(self, parts, name, mode)
            sft.Tree.create = w_create
        install.main()
    except SystemExit as e:
        result['exit'] = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        result['message'] = None if isinstance(e.code, int) or e.code is None else str(e.code)
    except BaseException as e:  # the old installers raise plain exceptions on some of these paths
        result['exit'] = 'exception'
        result['message'] = f'{type(e).__name__}: {e}'
    result.update(fired=state['fired'], at=state['at'], moved_listing=state['moved_listing'],
                  outside_after_attack=state['outside_after_attack'])
    with real_open(spec['result'], 'w') as f:
        json.dump(result, f)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'race':
        _race_child(json.loads(sys.argv[2]))
