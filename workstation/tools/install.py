#!/usr/bin/env python3
"""Install the snapshot in this repository onto this machine.

  python3 tools/install.py                  install everything (files, then system files, docker, systemd)
  python3 tools/install.py --verify         check the installed files against the snapshot; change nothing
  python3 tools/install.py --target-root D  files only, into D/<path relative to home> (for testing a snapshot)
  python3 tools/install.py --rollback       undo an interrupted install instead of resuming it

Options: --only COMPONENTS (comma separated ids from manifest/components.json), --packs DIR (pack cache, default
~/.cache/opencode-setup/packs), --skip-system, --skip-docker, --skip-services, --start, --dry-run.

--with PROFILES (comma separated) adds the parts that depend on this workstation's hardware or its second host, which
are left out otherwise: gpu-host (local model serving, GPU baseline and tuning scripts: only for the same GPUs) and
deb-peer (SSH links to the second host). A component named by --only is installed whatever its profile.

Nothing is deleted: an entry that exists with different content is moved aside to
<path>.before-opencode-setup-<time>[-N]; an existing backup is never overwritten. Secrets and state are never in the
snapshot; the report lists what is missing and how to bring it over.

While other processes use the target (tools/safetree.py has the details):
- Install holds an exclusive flock on the target directory inode (verify a shared one), as well as the
  install.lock file. Replacing that file cannot split the directory lock. A conflicting operation exits 75.
- Every write goes through directory file descriptors opened from the target root without following symlinks. A
  symlink where a directory is needed is refused; a directory moved or replaced while the installer works in it
  stops the run with status 3 and attempts to take back the change in progress.
  Namespace syscalls run in a Landlock-constrained internal worker. File bytes/modes/times are prepared in an
  anonymous inode and published atomically. Existing files keep an unchanged preimage; directory metadata uses
  exact-inode preimages and restores them if a concurrent rename invalidates the transaction.
- A file with more hard links than the snapshot accounts for may also be linked from outside the target: it is
  never modified, replaced or moved; the run reports it and fails until you move it away yourself.
- Every change is announced first in <target>/.local/state/opencode-setup/install-journal.jsonl. When a run is
  killed or stops, the next run resumes it (removes its temporary files and checks every entry again, leaving the
  ones that are already right alone), or --rollback undoes it: what it created is removed, what it moved aside is
  put back, and modes and times it changed are restored.
"""
import tempfile, shlex
import argparse, contextlib, errno, fcntl, hashlib, json, os, re, secrets, shutil, socket, stat, struct, subprocess, sys, tarfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ocsetup as oc  # noqa: E402
import safetree as sf  # noqa: E402

STAMP = time.strftime('%Y%m%dT%H%M%S')
PLACEHOLDER = 'opencode-setup-placeholder-copy-the-real-secret-from-the-old-machine'
# tokens that only connect local services: a new random value on a new host, written to every file that carries it
HOST_GENERATED = {
    '.local/state/opencode-code-intelligence/gateway.token': {
        '.local/state/opencode-code-intelligence/gateway.token': '{token}\n',
        '.local/state/opencode-code-intelligence/gateway.env': 'OPENCODE_SHARED_CODE_AUTHORIZATION=Bearer {token}\n',
    },
    # the media-analysis service and the MCP entry in opencode.jsonc read the same file
    '.local/state/opencode-media-analysis/auth.token': {
        '.local/state/opencode-media-analysis/auth.token': '{token}',
    },
    # the same for the media-upload service (capture_http.py --token-file) since 2026-11-12
    '.local/state/opencode-media-upload/auth.token': {
        '.local/state/opencode-media-upload/auth.token': '{token}',
    },
}
# OpenCode's own service settings: a password that only local clients use, with the fields the clients need to find
# the service (written as JSON; the home path is the snapshot's, which this setup always has)
# Tokens a local service and its local clients share (both read the same file): made fresh on a new host.
LOCAL_TOKENS = [
    '.local/state/opencode-rag-cpu/client.token',
    '.local/state/opencode-voice/cpu.token',
    '.local/state/opencode-media/gateway.token',
]

SERVICE_FILES = {
    '.config/opencode/service.json': lambda home, token: {
        'password': token, 'port': 29374, 'command': [f'{home}/.local/bin/opencode'],
        'supervisor': {'kind': 'systemd-user', 'unit': 'opencode.service'}},
    '.config/opencode/service-local.json': lambda home, token: {'hostname': '127.0.0.1', 'port': 49374, 'password': token},
    '.config/opencode/service-canonical.json': lambda home, token: {'password': token},
}
KERNEL_PROTECTED_HOST = '.local/state/cwk/protected/host.json'  # made on its machine by the canonical cutover
PRIVATE_DISPLAY = '.local/state/opencode-browser-private-display'   # :418's X authority (per host)
KERNEL_PLAIN = '.local/state/cwk/plain'   # the plain Kernel's ledger, socket and config on a host without it
STATE = ('.local', 'state', 'opencode-setup')   # lock, journal and provisioning record, inside the target
LOCK = 'install.lock'
EXIT_UNSAFE = 3     # stopped: unsafe path, or the target changed underneath; inspect the recorded operation
EXIT_LOCKED = 75    # another install or verify of the same target is running (EX_TEMPFAIL)
CHUNK = 1 << 20


def login_names():
    """This user's login name and primary group name: they may differ from the snapshot's (home, uid and gid may not)."""
    import grp, pwd
    return pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name


def user_dropins(rows, old, user, group):
    """Drop-ins for system units that name the snapshot's user: User=/Group= and `--machine=<old>@.host` lines are
    restated for this user, so the captured unit stays byte for byte and `--verify` still holds."""
    out = []
    for r in rows:
        if not r['p'].endswith('.service'):
            continue
        try:
            text = (oc.SYSTEM_TREE / r['p'].lstrip('/')).read_text()
        except (OSError, UnicodeDecodeError):
            continue
        lines = []
        if re.search(rf'^User={re.escape(old)}$', text, re.M):
            lines.append(f'User={user}')
        if re.search(rf'^Group={re.escape(old)}$', text, re.M):
            lines.append(f'Group={group}')
        for key in ('ExecStart', 'ExecStop'):
            found = [l for l in text.splitlines() if l.startswith(key + '=') and f'--machine={old}@' in l]
            if found:
                lines.append(f'{key}=')
                lines += [l.replace(f'--machine={old}@', f'--machine={user}@') for l in found]
        if lines:
            out.append((r['p'] + '.d/50-opencode-setup-user.conf',
                        '# written by opencode-setup: this machine\'s login name for a unit captured with ' + old + '\n'
                        '[Service]\n' + '\n'.join(lines) + '\n'))
    return out


def log(*a):
    print(*a, flush=True)


def sha_of(path):
    try:
        return oc.sha256_file(path, drop_cache=False)
    except OSError:
        return None


def fd_chunks(fd):
    off = 0
    while True:
        b = os.pread(fd, CHUNK, off)
        if not b:
            return
        off += len(b)
        yield b


def sha_fd(fd):
    h = hashlib.sha256()
    for b in fd_chunks(fd):
        h.update(b)
    return h.hexdigest()


def path_chunks(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield from fd_chunks(fd)
    finally:
        os.close(fd)


def run(cmd, check=True, **kw):
    log('  $', ' '.join(cmd))
    return subprocess.run(cmd, check=check, **kw)


def backup_name(name, attempt):
    suffix = f'.before-opencode-setup-{STAMP}' + (f'-{attempt}' if attempt else '')
    raw, tail = os.fsencode(name), os.fsencode(suffix)
    if len(raw) + len(tail) <= sf.NAME_MAX:
        return name + suffix
    short = raw[:sf.NAME_MAX - len(tail) - 13] + b'~' + hashlib.sha256(raw).hexdigest()[:12].encode()
    return os.fsdecode(short) + suffix


@contextlib.contextmanager
def seen(rel):
    """Around operations on a target entry the installer has just looked at: if it (or its directory) is gone or
    is no longer a directory now, another process changed the tree."""
    try:
        yield
    except (FileNotFoundError, NotADirectoryError) as e:
        raise sf.TreeChanged(f'{rel} was removed or replaced while installing ({e.strerror})') from None


def fingerprint(rows):
    h = hashlib.sha256()
    for r in rows:
        h.update(f'{r["t"]}\0{r["p"]}\n'.encode('utf-8', 'surrogateescape'))
    return h.hexdigest()


class Locked(Exception):
    pass


class ContentMismatch(Exception):
    pass


class Journal:
    """Write-ahead record of one install run: <target>/.local/state/opencode-setup/install-journal.jsonl.

    Each change to the target is announced with one O_APPEND write before it is made, so the record is in the file
    even when the process is killed right after it. Rows are named by their position in the sorted selection (the
    header holds a fingerprint of that selection):
      {"c": i[, "t": tmp]}                   create row i (directory, file through a temporary name, symlink, link)
      {"a": i, "b": name}                    move the entry at row i's path aside to `name` (same directory)
      {"m": i, "o": [mode, mtime_ns, ino]}   change mode/mtime of an entry the run did not create (old values)
      {"D": path}                            create a directory that is not a row (a parent, a secret's directory)
      {"w": path, "t": tmp, ...}             create a file that is not a row (placeholder secret, record, cache)
    The file exists only while a run is active or was interrupted; a run that ends archives it as
    journal-<run>-<outcome>.jsonl."""
    ACTIVE = 'install-journal.jsonl'

    def __init__(self, tree, run, header):
        self.tree, self.run = tree, run
        temporary = '.journal-' + run
        self.fd = tree.create(STATE, temporary)
        tree.rename_noreplace(STATE, temporary, self.ACTIVE)
        fcntl.fcntl(self.fd, fcntl.F_SETFL, os.O_APPEND)
        self.rec({'op': 'begin', 'run': run, **header})
        os.fsync(self.fd)

    def rec(self, obj):
        sf.write_all(self.fd, (json.dumps(obj, separators=(',', ':'), ensure_ascii=True) + '\n').encode())

    def close(self, outcome):
        self.rec({'op': 'end', 'outcome': outcome})
        os.fsync(self.fd)
        os.close(self.fd)
        self.fd = None
        Journal.archive(self.tree, self.run, outcome)

    @staticmethod
    def archive(tree, run, outcome):
        tree.rename_noreplace(STATE, Journal.ACTIVE, f'journal-{run}-{outcome}.jsonl')

    @staticmethod
    def append(tree):
        """An O_APPEND fd of the active journal, to add notes to a run that is being resumed or rolled back."""
        fd = os.open(Journal.ACTIVE, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=tree.dir(STATE))
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
            os.close(fd)
            raise sf.UnsafePath('install journal is not a private regular file')
        return fd

    @staticmethod
    def note(tree, obj, fd=None):
        """Append one note. With an fd from append() the note is only written (it survives a killed process; the
        caller fsyncs when it is done), otherwise it is written and fsynced on its own."""
        line = (json.dumps(obj, separators=(',', ':')) + '\n').encode()
        if fd is not None:
            sf.write_all(fd, line)
            return
        fd = Journal.append(tree)
        try:
            sf.write_all(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def load(tree):
        """(header, records) of an interrupted run, or None."""
        try:
            fd, _ = tree.open_read(STATE + (Journal.ACTIVE,))
        except FileNotFoundError:
            return None
        try:
            data = b''.join(fd_chunks(fd))
        finally:
            os.close(fd)
        lines = data.split(b'\n')
        lines.pop()  # b'' after the last newline, or a record cut short by a kill (its operation never started)
        recs = []
        for k, line in enumerate(lines):
            try:
                recs.append(json.loads(line))
            except ValueError:
                raise SystemExit(f'the install journal is damaged at line {k + 1}; see {sf.join(STATE)}') from None
        if not recs or recs[0].get('op') != 'begin':
            raise SystemExit(f'the install journal in {sf.join(STATE)} has no begin record')
        return recs[0], recs[1:]


class Installer:
    def __init__(self, a):
        self.a = a
        self.snap = oc.load_json(oc.MANIFEST / 'snapshot.json')
        if not self.snap:
            raise SystemExit('manifest/snapshot.json missing: this checkout has no snapshot')
        self.comps = oc.load_components()
        self.packs = oc.load_json(oc.MANIFEST / 'packs.json', {'packs': []})['packs']
        self.docker = oc.load_json(oc.MANIFEST / 'docker.json')
        self.omitted = oc.load_json(oc.MANIFEST / 'omitted.json', [])
        self.index = oc.load_index()
        self.only = set(a.only.split(',')) if a.only else None
        known = set(self.index)
        if self.only and self.only - known:
            raise SystemExit(f'unknown components: {sorted(self.only - known)}; known: {sorted(known)}')
        self.profiles = set(filter(None, (a.with_ or '').split(',')))
        profile_of = {c['id']: c['profile'] for c in self.comps.get('components', []) if c.get('profile')}
        system_rows = self.index.pop('system', [])
        offered = set(profile_of.values()) | {r['profile'] for r in system_rows if r.get('profile')}
        if self.profiles - offered:
            raise SystemExit(f'unknown profiles: {sorted(self.profiles - offered)}; known: {sorted(offered)}')
        # left out unless asked for: parts bound to this workstation's hardware or its second host
        self.left_out = {cid: profile for cid, profile in profile_of.items()
                         if profile not in self.profiles and not (self.only and cid in self.only)}
        self.system_rows = [r for r in system_rows if not r.get('profile') or r['profile'] in self.profiles]
        self.rows = self.select(self.only)
        self.old_home = Path(self.snap['home'])
        self.home = Path(a.as_home) if getattr(a, 'as_home', None) else (Path.home() if not a.target_root else self.old_home)
        self.relocating = (str(self.home) != str(self.old_home) or os.getuid() != self.snap['uid'])
        if self.relocating:
            for r in self.rows:  # absolute symlink targets into the old home follow the new one
                if r['t'] == 'l' and (r['l'] == str(self.old_home) or r['l'].startswith(str(self.old_home) + '/')):
                    r['l'] = str(self.home) + r['l'][len(str(self.old_home)):]
        # Preserve symlinks for safetree to reject. resolve() silently trusted a redirected target root.
        self.root = Path(os.path.abspath(os.path.expanduser(a.target_root))) if a.target_root else None
        self.base = self.root or self.home
        self.cache = Path(a.packs).expanduser() if a.packs else Path.home() / '.cache/opencode-setup/packs'
        self.moved, self.problems, self.provisioned, self.refused = [], [], [], []
        self.tree = self.j = self.lock_fd = None
        self.run = secrets.token_hex(6)
        self.trees, self.pack_fds = [], {}
        self.groups, self.first_ids = {}, {}
        self.owned_backups = []
        self.counts = {'written': 0, 'present': 0, 'meta': 0, 'linked': 0}

    def select(self, only):
        """Rows of the selected components, sorted by depth then path. An entry listed identically by two components
        is kept once; a conflicting duplicate is kept so that validate_rows refuses it."""
        seen, rows = {}, []
        for cid, crows in self.index.items():
            if (only and cid not in only) or cid in self.left_out:
                continue
            for r in crows:
                first = seen.setdefault(r['p'], r)
                if first is r or first != r:
                    rows.append(r)
        rows.sort(key=lambda r: (r['p'].count('/'), r['p']))
        return rows

    def dest(self, rel):
        """Display path of a snapshot entry in the target (never used to write)."""
        return self.base.joinpath(*sf.split(rel))

    # ------------------------------------------------------------ preflight
    def validate_rows(self):
        """Refuse an index that cannot be installed safely, before anything is written."""
        errors, by_path = [], {}
        state = sf.join(STATE)
        for r in self.rows:
            p = r.get('p')
            try:
                sf.split(p)
            except sf.UnsafePath as e:
                errors.append(str(e))
                continue
            if p == state or p.startswith(state + '/') or (state.startswith(p + '/') and r.get('t') != 'd'):
                errors.append(f'{p}: collides with the installer state directory {state}')
            if r.get('t') not in ('d', 'f', 'h', 'l'):
                errors.append(f'{p}: unknown entry type {r.get("t")!r}')
            m = r.get('m')
            if r.get('t') != 'l' and (not isinstance(m, int) or not 0 <= m <= 0o1777):
                errors.append(f'{p}: mode {m!r} is not a plain permission mode (setuid/setgid are not installed)')
            if not isinstance(r.get('mt'), int):
                errors.append(f'{p}: missing mtime')
            if r.get('t') in ('f', 'h'):
                if not (isinstance(r.get('h'), str) and re.fullmatch(r'[0-9a-f]{64}', r['h'])):
                    errors.append(f'{p}: bad sha256')
                if not isinstance(r.get('z'), int) or r['z'] < 0:
                    errors.append(f'{p}: bad size')
                if r.get('k') not in ('git', 'pack'):
                    errors.append(f'{p}: unknown source {r.get("k")!r}')
            if r.get('t') == 'l' and (not isinstance(r.get('l'), str) or not r['l'] or '\0' in r['l']):
                errors.append(f'{p}: bad symlink target')
            if by_path.setdefault(p, r) is not r:
                errors.append(f'{p}: listed twice with different contents')
        for r in self.rows:
            parent = r['p'].rpartition('/')[0]
            if parent and parent in by_path and by_path[parent]['t'] != 'd':
                errors.append(f'{r["p"]}: its parent {parent} is not a directory in the index')
            if r['t'] == 'h':
                try:
                    sf.split(r.get('l'))
                except sf.UnsafePath:
                    errors.append(f'{r["p"]}: bad hard link target')
                    continue
                first = by_path.get(r['l'])
                if first is not None and (first['t'] != 'f' or first.get('h') != r.get('h')):
                    errors.append(f'{r["p"]}: hard link to {r["l"]}, which is not a file with the same content')
        if errors:
            for e in errors[:50]:
                log('  ', e)
            raise SystemExit(f'the snapshot index has {len(errors)} unsafe or conflicting entries; nothing was written')

    def preflight(self):
        if not self.root:
            if Path.home() != self.home:
                raise SystemExit(f'installing for home {self.home}, but this user\'s home is {Path.home()}')
            if self.relocating:
                log(f'relocating: captured for {self.old_home} (uid {self.snap["uid"]}), installing for {self.home} '
                    f'(uid {os.getuid()}): files that name the home path or /run/user/<uid> are rewritten after they are '
                    'verified, and the manifests that record their hashes are resealed (host-adjustments.json)')
        for tool in ('zstd',):
            if not shutil.which(tool):
                raise SystemExit(f'{tool} is required (sudo apt install {tool})')
        self.validate_rows()
        need = sum(r.get('z', 0) for r in self.rows if r['t'] == 'f')
        log(f'snapshot {self.snap["tag"]} from {self.snap["host"]} ({self.snap["created_at"]}), core {self.snap["core"]["version"]}')
        if self.a.verify or self.a.rollback:
            return
        base = self.base
        while not base.exists():
            base = base.parent
        free = shutil.disk_usage(base).free
        # files already in place with the right size (a run that is resumed or repeated) need no new space; their
        # content is checked when they are written or verified, this only sizes the disk
        present = 0
        for r in self.rows:
            if r['t'] == 'f' and r.get('z'):
                try:
                    if os.lstat(self.base / r['p']).st_size == r['z']:
                        present += r['z']
                except OSError:
                    pass
        need -= present
        log(f'{len(self.rows)} entries, {oc.human(need)} of files still to write; free space {oc.human(free)}')
        if free < need * 1.2 + (2 << 30):
            raise SystemExit(f'not enough free disk space: {oc.human(need)} of files still to write needs about '
                             f'{oc.human(int(need * 1.2) + (2 << 30))}, {oc.human(free)} free')

    # ------------------------------------------------------------ lock
    def lock(self, exclusive):
        """flock the target's install.lock: exclusive to install, shared to verify. None when there is no lock file
        yet (verify only; it then checks afterwards that no install started meanwhile)."""
        t = self.tree
        # The root inode is the stable lock identity. A pathname lock alone can be unlinked/replaced while held,
        # letting two cooperating installers acquire different lock files and write the same target at once.
        # Acquire this before creating even the state directory; verify remains entirely read-only.
        try:
            fcntl.flock(t.root_fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            activity = 'another install or verify of' if exclusive else 'an install of'
            raise Locked(f'{activity} {t.root} is running; the target directory is locked') from None
        if exclusive:
            t.dir(STATE[:-1], create=True)
            t.dir(STATE, create=True, mode=0o700)
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        else:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        for _ in range(20):
            try:
                dfd = t.dir(STATE)
                fd = os.open(LOCK, flags, 0o600, dir_fd=dfd)
            except FileNotFoundError:
                if not exclusive:
                    return None
                temporary = '.lock-' + secrets.token_hex(8)
                candidate = t.create(STATE, temporary)
                os.close(candidate)
                try:
                    t.rename_noreplace(STATE, temporary, LOCK)
                except FileExistsError:
                    t.unlink(STATE, temporary)
                continue
            except OSError as e:
                if e.errno == errno.ELOOP:
                    raise sf.UnsafePath(f'{sf.join(STATE + (LOCK,))} is a symlink') from None
                raise
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                os.close(fd)
                raise sf.UnsafePath(f'{sf.join(STATE + (LOCK,))} is not a private regular file')
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                holder = os.pread(fd, 64, 0).decode(errors='replace').strip() or '?'
                os.close(fd)
                if exclusive:
                    raise Locked(f'another install or verify of {t.root} is running (the last install was pid '
                                 f'{holder}); try again when it has finished') from None
                raise Locked(f'an install of {t.root} is running (pid {holder}); verify again when it has finished') from None
            # the name must still be the locked inode: a lock file replaced in between would split the lock
            try:
                cur = os.stat(LOCK, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                cur = None
            if cur is not None and sf.ident(cur) == sf.ident(os.fstat(fd)):
                break
            os.close(fd)
        else:
            raise sf.TreeChanged('the install lock file keeps being replaced')
        self.lock_fd = fd
        return fd

    def install_started(self):
        """After a verify that found no lock file: did an install take the lock (or leave a journal) meanwhile?"""
        try:
            return (self.tree.lstat(STATE + (LOCK,)) is not None
                    or self.tree.lstat(STATE + (Journal.ACTIVE,)) is not None)
        except (sf.UnsafePath, sf.TreeChanged):
            return True

    # ------------------------------------------------------------ packs
    def needed_packs(self):
        want = {r['h'] for r in self.rows if r['t'] in ('f', 'h') and r.get('k') == 'pack'}
        if self.docker and not self.a.skip_docker and not self.root:
            want |= {i['blob'] for i in self.docker['images'] if i.get('blob')}
        packs = [p for p in self.packs if want & set(p['blobs'])]
        missing = want - {b for p in packs for b in p['blobs']}
        if missing:
            raise SystemExit(f'{len(missing)} blobs are in no pack: the snapshot is incomplete')
        return packs, want

    def cache_tree(self):
        """(tree, parts) of the pack cache: inside the target tree when it lies below the target root (the default
        for a real install), else a tree anchored at the cache directory itself."""
        cache = os.path.abspath(self.cache)
        root = self.tree.root
        if cache == root or cache.startswith(root + '/'):
            parts = sf.split(os.path.relpath(cache, root)) if cache != root else ()
            if not self.a.dry_run:
                self.tree.dir(parts, create=True, on_create=self.implied)
            return self.tree, parts
        t = sf.Tree(cache, create=not self.a.dry_run)
        self.trees.append(t)
        return t, ()

    def pack_fd(self, tree, parts, p):
        """fd of a cached pack whose size and sha256 match packs.json (opened without following a symlink), or
        None. Unpacking reads this same fd, never the path again."""
        try:
            fd, st = tree.open_read(parts + (p['name'],))
        except (FileNotFoundError, sf.UnsafePath):
            return None
        if st.st_size == p['size'] and sha_fd(fd) == p['sha256']:
            return fd
        os.close(fd)
        return None

    def fetch(self, packs):
        if not packs:
            return
        try:
            tree, parts = self.cache_tree()
        except FileNotFoundError:
            tree, parts = None, ()  # dry run without a cache directory
        repo = self.snap.get('repo')
        for p in packs:
            fd = self.pack_fd(tree, parts, p) if tree else None
            if fd is not None:
                self.pack_fds[p['name']] = fd
                continue
            if self.a.dry_run:
                log(f'would download {p["name"]} ({oc.human(p["size"])}) from release {p["release"]}')
                continue
            if not shutil.which('curl'):
                raise SystemExit(f'curl is needed to download the packs (sudo apt install curl), or put them in {self.cache}')
            log(f'downloading {p["name"]} ({oc.human(p["size"])}) from {repo} release {p["release"]}')
            # gh receives only an anonymous output descriptor. It cannot resolve a renamed cache directory
            # while downloading; publication and replacement remain inside the same kernel namespace boundary.
            tmp = f'.download-{self.run}-{secrets.token_hex(4)}'
            fd = tree.create(parts, tmp)
            try:
                # public release assets: anonymous HTTPS, retried; the sha256 below is what makes it trusted
                url = f'https://github.com/{repo}/releases/download/{p["release"]}/{p["name"]}'
                completed = subprocess.run(['curl', '-fL', '--retry', '5', '--retry-delay', '3', '--proto', '=https',
                                            '-sS', url], stdout=fd)
                if completed.returncode or os.fstat(fd).st_size != p['size'] or sha_fd(fd) != p['sha256']:
                    raise SystemExit(f'{p["name"]}: the download does not match its sha256 {p["sha256"]}')
                os.fsync(fd)
                tree.replace(parts, tmp, p['name'])
                tree.check(parts)
                self.pack_fds[p['name']] = fd
                fd = None
            finally:
                if fd is not None:
                    tree.unlink_if(parts, tmp, sf.ident(os.fstat(fd)))
                    os.close(fd)

    def close_packs(self):
        for fd in self.pack_fds.values():
            os.close(fd)
        self.pack_fds.clear()

    # ------------------------------------------------------------ files
    def implied(self, parts):
        """Journal hook: a directory that is not a snapshot row is about to be created."""
        if self.j and self.j.fd is not None:
            self.j.rec({'D': sf.join(parts)})

    def move_aside(self, i, parts, st):
        """Rename the entry at `parts` (whatever it is; nothing is followed) to an unused backup name in the same
        directory. RENAME_NOREPLACE never lets it replace an existing backup."""
        dparts, name = parts[:-1], parts[-1]
        self.tree.check(dparts)
        for attempt in range(1000):
            b = backup_name(name, attempt)
            self.j.rec({'a': i, 'b': b} if i is not None else {'A': sf.join(parts), 'b': b})
            try:
                self.tree.rename_noreplace(dparts, name, b)
            except FileExistsError:
                continue
            except FileNotFoundError:
                raise sf.TreeChanged(f'{sf.join(parts)} disappeared while installing') from None
            self.tree.forget(parts, subtree=stat.S_ISDIR(st.st_mode))
            self.moved.append(str(self.base.joinpath(*dparts, b)))
            moved = self.tree.lstat(dparts + (b,))
            if moved is None or sf.ident(moved) != sf.ident(st):
                raise sf.TreeChanged(f'{sf.join(parts)} changed while it was being moved aside; what was there '
                                     f'is kept as {b}')
            try:
                self.tree.check(dparts)
            except sf.TreeChanged:
                try:  # the directory left the tree: give the entry its own name back there
                    self.tree.rename_noreplace(dparts, b, name)
                except OSError:
                    pass
                raise
            self.owned_backups.append(dparts + (b,))
            return b
        raise FileExistsError(f'no unused backup name for {sf.join(parts)}')

    def foreign_links(self, p, st):
        """Hard links to this inode that the snapshot does not account for (they may be outside the target)."""
        if st.st_nlink <= 1:
            return 0
        ours = 0
        for m in self.groups.get(p, (p,)):
            if m == p:
                ours += 1
                continue
            o = self.tree.lstat(sf.split(m))
            if o is not None and sf.ident(o) == sf.ident(st):
                ours += 1
        for backup in self.owned_backups:
            saved = self.tree.lstat(backup)
            if saved is not None and sf.ident(saved) == sf.ident(st):
                ours += 1
        return max(0, st.st_nlink - ours)

    def refuse(self, p, nlink, foreign, why):
        self.refused.append(p)
        self.problems.append(f'refused {p}: it has {nlink} hard links, {foreign} not from this snapshot (possibly '
                             f'outside the target), and {why}; left untouched. Move it away yourself and run again.')

    def ensure_file(self, i, r):
        """Make room for row i's file. 'ok' when the entry already matches (its mode and mtime are fixed through an
        fd of that inode), 'write' when a new file must be written, 'refused' for a foreign hard link."""
        parts = sf.split(r['p'])
        if not self.a.dry_run:
            self.tree.dir(parts[:-1], create=True, on_create=self.implied)
        st = self.tree.lstat(parts)
        if st is None:
            return 'write'
        if stat.S_ISREG(st.st_mode):
            foreign = self.foreign_links(r['p'], st)
            try:
                with seen(r['p']):
                    fd, fst = self.tree.open_read(parts)
            except PermissionError:
                fd = None  # unreadable: cannot be compared, so it is kept aside below
            if fd is not None:
                try:
                    if sf.ident(fst) != sf.ident(st):
                        raise sf.TreeChanged(f'{r["p"]} was replaced while installing')
                    have = sha_fd(fd)
                    if have != r['h'] and have == self.adjusted_from(r):
                        self.counts['present'] += 1
                        return 'ok'  # rewritten for this host on purpose (relocation, host adjustment)
                    if fst.st_size == r['z'] and have == r['h']:
                        if r['p'] in self.groups:
                            self.first_ids[r['p']] = sf.ident(fst)
                        self.counts['present'] += 1
                        if stat.S_IMODE(fst.st_mode) == r['m'] and fst.st_mtime_ns == r['mt']:
                            return 'ok'
                        if foreign:
                            self.refuse(r['p'], fst.st_nlink, foreign, 'its mode or mtime differ from the snapshot')
                            return 'refused'
                        if self.a.dry_run:
                            log(f'would set mode/mtime of {self.dest(r["p"])}')
                            return 'ok'
                        # Do not mutate the hashed inode: a concurrent rename could move it outside the
                        # target before fchmod/futimens. Keep it as a preimage; write a private replacement.
                        self.move_aside(i, parts, fst)
                        self.counts['meta'] += 1
                        return 'write'
                finally:
                    os.close(fd)
            if foreign:
                self.refuse(r['p'], st.st_nlink, foreign, 'its content differs from the snapshot')
                return 'refused'
        if self.a.dry_run:
            log(f'would move aside {self.dest(r["p"])}')
            return 'write'
        self.move_aside(i, parts, st)
        return 'write'

    def write_new(self, i, r, source):
        """Write row i's file from `source` (byte chunks) under an exclusive temporary name in its own directory,
        check size and sha256 against the snapshot, set mode and mtime through the fd, then rename it into place
        without replacing anything. Returns an fd of the new inode (the caller closes it)."""
        parts = sf.split(r['p'])
        dparts, name = parts[:-1], parts[-1]
        self.tree.check(dparts)
        tmp, rec = f'.opencode-setup-{self.run}-{i}.tmp', {'c': i}
        while True:
            self.j.rec(rec)
            try:
                with seen(sf.join(dparts)):
                    fd = self.tree.create(dparts, tmp)
                break
            except FileExistsError:
                tmp = f'.opencode-setup-{self.run}-{i}-{secrets.token_hex(4)}.tmp'
                rec = {'c': i, 't': tmp}
        tid, placed = sf.ident(os.fstat(fd)), False
        try:
            self.tree.check(dparts)  # the directory may have left the tree just before the file was created
            h, n = hashlib.sha256(), 0
            for b in source:
                h.update(b)
                sf.write_all(fd, b)
                n += len(b)
            if n != r['z'] or h.hexdigest() != r['h']:
                raise ContentMismatch(f'content mismatch for {r["p"]}: got {n} bytes sha256 {h.hexdigest()}, '
                                      f'expected {r["z"]} bytes {r["h"]}')
            sf.set_meta(fd, r['m'], r['mt'])
            try:
                with seen(r['p']):
                    self.tree.rename_noreplace(dparts, tmp, name)
            except FileExistsError:
                raise sf.TreeChanged(f'{r["p"]} appeared while installing') from None
            placed = True
            now = self.tree.lstat(parts)
            if now is None or sf.ident(now) != tid:
                raise sf.TreeChanged(f'{r["p"]} was replaced right after it was written')
            self.tree.check(dparts)
        except BaseException:
            try:
                self.tree.unlink_if(dparts, name if placed else tmp, tid)
            except OSError:
                pass
            os.close(fd)
            raise
        if r['p'] in self.groups:
            self.first_ids[r['p']] = tid
        self.counts['written'] += 1
        return fd

    def ensure_dir(self, i, r):
        parts = sf.split(r['p'])
        self.tree.dir(parts[:-1], create=True, on_create=self.implied)
        st = self.tree.lstat(parts)
        if st is not None and not stat.S_ISDIR(st.st_mode):
            self.move_aside(i, parts, st)
            st = None
        if st is None:
            self.tree.check(parts[:-1])
            self.j.rec({'c': i})
            try:
                with seen(r['p']):
                    self.tree.mkdir(parts[:-1], parts[-1], 0o700)
                    fd = self.tree.dir(parts)
            except FileExistsError:
                raise sf.TreeChanged(f'{r["p"]} appeared while installing') from None
            try:
                self.tree.check(parts)
                self.tree.guarded_meta(parts, fd, 0o700)  # writable while filling; the final mode is applied at the end
            except BaseException:
                pfd = self.tree.dir(parts[:-1])
                try:
                    if sf.ident(os.stat(parts[-1], dir_fd=pfd, follow_symlinks=False)) == self.tree.pinned(parts):
                        self.tree.rmdir(parts[:-1], parts[-1])
                except OSError:
                    pass
                self.tree.forget(parts)
                raise
            self.counts['written'] += 1
            return
        with seen(r['p']):
            fd = self.tree.dir(parts)
        cur = os.fstat(fd)
        mode = stat.S_IMODE(cur.st_mode)
        if mode & 0o700 != 0o700 and r['m'] & 0o700 == 0o700:
            self.j.rec({'m': i, 'o': [mode, cur.st_mtime_ns, cur.st_ino]})
            self.tree.guarded_meta(parts, fd, mode | 0o700)

    def finish_dir(self, i, r):
        with seen(r['p']):
            fd = self.tree.dir(sf.split(r['p']))
        cur = os.fstat(fd)
        # Directory mtime reflects its actual children and is not part of verify_one's contract. Do not
        # rewrite it or temporarily make an already-correct immutable release writable on every rerun.
        if stat.S_IMODE(cur.st_mode) == r['m']:
            return
        self.j.rec({'m': i, 'o': [stat.S_IMODE(cur.st_mode), cur.st_mtime_ns, cur.st_ino]})
        self.tree.guarded_meta(sf.split(r['p']), fd, r['m'], r['mt'])

    def ensure_link(self, i, r):
        """Hard link row i to its first path (installed or found intact earlier in this run)."""
        parts, first = sf.split(r['p']), sf.split(r['l'])
        want = self.first_ids.get(r['l'])
        if want is None:
            self.problems.append(f'hard link {r["p"]} not made: {r["l"]} was not installed')
            return
        if not self.a.dry_run:
            self.tree.dir(parts[:-1], create=True, on_create=self.implied)
        st = self.tree.lstat(parts)
        if st is not None:
            if stat.S_ISREG(st.st_mode) and sf.ident(st) == want:
                self.counts['present'] += 1
                return
            if self.ensure_file(i, r) != 'write':
                return
        if self.a.dry_run:
            return
        self.tree.check(parts[:-1])
        self.j.rec({'c': i})
        cur = self.tree.lstat(first)
        if cur is None or sf.ident(cur) != want:
            raise sf.TreeChanged(f'{r["l"]} changed before {r["p"]} could be linked to it')
        try:
            with seen(r['p']):
                self.tree.link(first, parts)
        except FileExistsError:
            raise sf.TreeChanged(f'{r["p"]} appeared while installing') from None
        except OSError as e:
            if e.errno not in (errno.EXDEV, errno.EMLINK, errno.EPERM, errno.ENOTSUP):
                raise
            with seen(r['l']):
                sfd, sst = self.tree.open_read(first)  # cannot hard link here: an independent copy of the same bytes
            try:
                if sf.ident(sst) != want:
                    raise sf.TreeChanged(f'{r["l"]} changed before {r["p"]} could be copied from it')
                os.close(self.write_new(i, r, fd_chunks(sfd)))
            finally:
                os.close(sfd)
            return
        now = self.tree.lstat(parts)
        try:
            if now is None or sf.ident(now) != want:
                raise sf.TreeChanged(f'{r["l"]} was replaced while {r["p"]} was linked to it')
            self.tree.check(parts[:-1])
            self.tree.check(first[:-1])
        except sf.TreeChanged:
            src = self.tree.lstat(first)
            if now is not None and src is not None and sf.ident(now) == sf.ident(src):
                self.tree.unlink_if(parts[:-1], parts[-1], sf.ident(now))  # only a second name of that inode
            raise
        self.counts['linked'] += 1

    def ensure_symlink(self, i, r):
        parts = sf.split(r['p'])
        if not self.a.dry_run:
            self.tree.dir(parts[:-1], create=True, on_create=self.implied)
        st = self.tree.lstat(parts)
        with seen(r['p']):
            same = st is not None and stat.S_ISLNK(st.st_mode) and self.tree.readlink(parts) == r['l']
        if same:
            self.counts['present'] += 1
            if st.st_mtime_ns != r['mt'] and not self.a.dry_run:
                self.j.rec({'m': i, 'o': [None, st.st_mtime_ns, st.st_ino]})
                try:
                    self.tree.utime_nofollow(parts, r['mt'])
                except OSError:
                    pass
            return
        if self.a.dry_run:
            if st is not None:
                log(f'would move aside {self.dest(r["p"])}')
            return
        if st is not None:
            self.move_aside(i, parts, st)
        self.tree.check(parts[:-1])
        self.j.rec({'c': i})
        try:
            with seen(r['p']):
                self.tree.symlink(r['l'], parts)
        except FileExistsError:
            raise sf.TreeChanged(f'{r["p"]} appeared while installing') from None
        with seen(r['p']):
            now = self.tree.lstat(parts)
            if now is None or not stat.S_ISLNK(now.st_mode) or self.tree.readlink(parts) != r['l']:
                raise sf.TreeChanged(f'{r["p"]} was replaced right after it was created')
        try:
            self.tree.check(parts[:-1])
        except sf.TreeChanged:
            self.tree.unlink_if(parts[:-1], parts[-1], sf.ident(now))
            raise
        try:
            self.tree.utime_nofollow(parts, r['mt'])
        except OSError:
            pass
        self.counts['written'] += 1

    def phase(self, name):
        if self.j and self.j.fd is not None:
            self.j.rec({'op': 'phase', 'name': name})

    def install_files(self, want):
        rows = self.rows
        selected = {r['p'] for r in rows if r['t'] == 'f'}
        dirs = [(i, r) for i, r in enumerate(rows) if r['t'] == 'd']
        # a hard link whose first path belongs to a component that is not being installed is written as a plain file
        files = [(i, r) for i, r in enumerate(rows) if r['t'] == 'f' or (r['t'] == 'h' and r['l'] not in selected)]
        hard = [(i, r) for i, r in enumerate(rows) if r['t'] == 'h' and r['l'] in selected]
        links = [(i, r) for i, r in enumerate(rows) if r['t'] == 'l']
        for _, r in hard:
            self.groups.setdefault(r['l'], [r['l']]).append(r['p'])
        for members in list(self.groups.values()):
            for m in members:
                self.groups[m] = members
        log(f'directories {len(dirs)}, files {len(files)}, hard links {len(hard)}, symlinks {len(links)}')
        if self.a.dry_run:
            for i, r in files + links:
                try:
                    (self.ensure_file if r['t'] != 'l' else self.ensure_symlink)(i, r)
                except (sf.UnsafePath, sf.TreeChanged) as e:
                    log(f'would refuse {r["p"]}: {e}')
            return
        self.phase('directories')
        for i, r in dirs:
            self.ensure_dir(i, r)
        for r in self.omitted:  # empty placeholders keep bind mounts and services from creating them root-owned
            if r['t'] == 'd' and (not self.only or r['c'] in self.only):
                parts = sf.split(r['p'])
                self.tree.dir(parts[:-1], create=True, on_create=self.implied)
                if self.tree.lstat(parts) is None:
                    self.tree.guarded_meta(parts, self.tree.dir(parts, create=True, mode=0o700, on_create=self.implied), r['m'])
        self.phase('files')
        todo = {}  # sha -> [(i, row)] still to write from packs
        git = 0
        for i, r in files:
            if self.ensure_file(i, r) != 'write':
                continue
            if r['k'] == 'git':
                os.close(self.write_new(i, r, path_chunks(oc.HOME_TREE.joinpath(*sf.split(r['p'])))))
                git += 1
            else:
                todo.setdefault(r['h'], []).append((i, r))
        log(f'from git: {git} written, {self.counts["present"]} already present; '
            f'from packs: {sum(map(len, todo.values()))} files')
        if todo:
            self.unpack(todo)
        self.phase('hard links')
        for i, r in hard:
            self.ensure_link(i, r)
        self.phase('symlinks')
        for i, r in links:
            self.ensure_symlink(i, r)
        self.phase('directory modes')
        for i, r in reversed(dirs):
            self.finish_dir(i, r)

    def unpack(self, todo):
        packs = [p for p in self.packs if set(p['blobs']) & set(todo)]
        for p in packs:
            fd = self.pack_fds.get(p['name'])
            if fd is None:
                raise SystemExit(f'{p["name"]} is not in the pack cache {self.cache}')
            log(f'unpacking {p["name"]}')
            os.lseek(fd, 0, os.SEEK_SET)
            z = subprocess.Popen(['zstd', '-dc'], stdin=fd, stdout=subprocess.PIPE)
            try:
                with tarfile.open(fileobj=z.stdout, mode='r|') as tar:
                    for m in tar:
                        sha = m.name.rsplit('/', 1)[-1]
                        if sha not in todo or not m.isfile():
                            continue
                        rows = todo.pop(sha)
                        src = tar.extractfile(m)
                        i, r = rows[0]
                        first = self.write_new(i, r, iter(lambda: src.read(CHUNK), b''))
                        try:
                            for i2, r2 in rows[1:]:
                                os.close(self.write_new(i2, r2, fd_chunks(first)))
                        finally:
                            os.close(first)
                while z.stdout.read(CHUNK):
                    pass
            except BaseException:
                z.kill()
                raise
            finally:
                z.stdout.close()
                rc = z.wait()
            if rc != 0:
                raise SystemExit(f'{p["name"]}: zstd failed')
        if todo:
            raise SystemExit(f'{len(todo)} blobs were not found in their packs')

    # ------------------------------------------------------------ secrets the config needs to load
    def create_new(self, rel, content, mode=0o600):
        """Create a file that is not a row and must not exist yet (a placeholder or generated secret). Never follows
        or replaces anything; False when something is already there."""
        parts = sf.split(rel)
        self.tree.dir(parts[:-1], create=True, mode=0o700, on_create=self.implied)
        if self.tree.lstat(parts) is not None:
            return False
        self.tree.check(parts[:-1])
        tmp = f'.opencode-setup-{self.run}-{secrets.token_hex(4)}.tmp'
        data = content if isinstance(content, bytes) else content.encode()
        self.j.rec({'w': rel, 't': tmp, 'h': hashlib.sha256(data).hexdigest()})
        with seen(sf.join(parts[:-1])):
            fd = self.tree.create(parts[:-1], tmp, mode)
        tid, placed = sf.ident(os.fstat(fd)), False
        try:
            self.tree.check(parts[:-1])
            sf.write_all(fd, data)
            os.fchmod(fd, mode)
            try:
                with seen(rel):
                    self.tree.rename_noreplace(parts[:-1], tmp, parts[-1])
            except FileExistsError:
                self.tree.unlink_if(parts[:-1], tmp, tid)
                return False
            placed = True
            self.tree.check(parts[:-1])
        except BaseException:
            try:
                self.tree.unlink_if(parts[:-1], parts[-1] if placed else tmp, tid)
            except OSError:
                pass
            raise
        finally:
            os.close(fd)
        return True

    def write_state(self, name, data):
        """Replace one of the installer's own files in its state directory (temporary name, then rename)."""
        tmp = f'.opencode-setup-{self.run}-{secrets.token_hex(4)}.tmp'
        if self.j and self.j.fd is not None:
            self.j.rec({'w': sf.join(STATE + (name,)), 't': tmp, 'state': 1})
        fd = self.tree.create(STATE, tmp)
        try:
            sf.write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        self.tree.replace(STATE, tmp, name)
        self.tree.check(STATE)

    def read_target(self, parts):
        fd, _ = self.tree.open_read(parts)
        try:
            return b''.join(fd_chunks(fd))
        finally:
            os.close(fd)

    def provision_missing_secrets(self):
        """OpenCode cannot load a location while a `{file:...}` that opencode.jsonc names is missing (every request
        fails with 500). A token that only links local services is generated fresh; an account key gets a visible
        placeholder, so the config loads and only that provider or MCP fails until the real key is copied over
        (tools/pull-from-old-machine.sh keeps the placeholder as a .before-pull backup). Values are never logged.
        Nothing is created where any entry (even a dangling symlink) already exists."""
        try:
            text = self.read_target(('.config', 'opencode', 'opencode.jsonc')).decode(errors='replace')
        except FileNotFoundError:
            return
        except sf.UnsafePath as e:
            self.problems.append(f'secrets not provisioned: {e}')
            return
        refs = sorted(set(re.findall(r'\{file:([^}]+)\}', text)))
        done = []
        for ref in refs:
            rel = ref[2:] if ref.startswith('~/') else ref[len(str(self.home)) + 1:] if ref.startswith(str(self.home) + '/') else None
            if rel is None:
                continue
            try:
                parts = sf.split(rel)
                st = self.tree.lstat(parts)
            except sf.UnsafePath as e:
                self.problems.append(f'secret {ref} not provisioned: {e}')
                continue
            if st is not None:
                if stat.S_ISLNK(st.st_mode):
                    self.problems.append(f'secret {rel} is a symlink; left as it is (not followed, not provisioned)')
                continue
            try:
                if rel in HOST_GENERATED:
                    token = secrets.token_urlsafe(32)
                    for sibling, fmt in HOST_GENERATED[rel].items():
                        if self.create_new(sibling, fmt.format(token=token)):
                            done.append({'path': sibling, 'kind': 'generated for this host'})
                elif self.create_new(rel, PLACEHOLDER):
                    done.append({'path': rel, 'kind': 'placeholder'})
            except sf.UnsafePath as e:
                self.problems.append(f'secret {ref} not provisioned: {e}')
        for rel in LOCAL_TOKENS:
            try:
                if self.tree.lstat(sf.split(rel)) is None and self.create_new(rel, secrets.token_urlsafe(32) + '\n'):
                    done.append({'path': rel, 'kind': 'generated for this host'})
            except sf.UnsafePath as e:
                self.problems.append(f'secret {rel} not provisioned: {e}')
        for rel, make in SERVICE_FILES.items():
            try:
                if self.tree.lstat(sf.split(rel)) is None and self.create_new(
                        rel, json.dumps(make(str(self.home), secrets.token_urlsafe(32)), indent=2) + '\n'):
                    done.append({'path': rel, 'kind': 'generated for this host'})
            except sf.UnsafePath as e:
                self.problems.append(f'secret {rel} not provisioned: {e}')
        self.record_provisioned(done)

    def record_provisioned(self, done):
        """Add what this run generated for the host to provisioned-secrets.json (paths and kinds, never values)."""
        if not done:
            return
        name = 'provisioned-secrets.json'
        try:
            old = json.loads(self.read_target(STATE + (name,)))
        except FileNotFoundError:
            old = []
        except (ValueError, sf.UnsafePath) as e:
            raise SystemExit(f'{sf.join(STATE + (name,))} is not a readable record: {e}') from None
        new = (old or []) + [{**x, 'at': STAMP, 'run': self.run} for x in done]
        self.write_state(name, (json.dumps(new, ensure_ascii=False, indent=1) + '\n').encode())
        self.provisioned = (self.provisioned or []) + done

    def provision_private_display(self):
        """The agent screen's private display :418: the folder capctl bind-mounts into every gui and media capability
        (the GIMP server cannot start without it: bwrap has no source path) and the X authority Xvfb reads with -auth
        (without it the display takes any client). Per-host state, never copied: a new cookie bound to this host's
        name, the entry `xauth add :418 . <cookie>` writes, made only where nothing is yet."""
        auth = PRIVATE_DISPLAY + '/Xauthority'
        if self.a.dry_run:
            return
        try:
            if self.tree.lstat(sf.split(auth)) is not None:
                return

            def field(b):
                return struct.pack('>H', len(b)) + b
            entry = (struct.pack('>H', 256) + field(socket.gethostname().encode()) + field(b'418')
                     + field(b'MIT-MAGIC-COOKIE-1') + field(secrets.token_bytes(16)))    # 256: FamilyLocal
            if self.create_new(auth, entry):
                self.private_display_made = True
                log(f'private display :418: made ~/{auth} for this host')
                self.record_provisioned([{'path': auth, 'kind': 'generated for this host'}])
        except sf.UnsafePath as e:
            self.problems.append(f'{auth} not made: {e}')

    # ------------------------------------------------------------ recovery
    def journal_rows(self, hdr):
        only = set(hdr['only'].split(',')) if hdr.get('only') else None
        rows = self.rows if only == self.only else self.select(only)
        if fingerprint(rows) != hdr.get('rows'):
            raise SystemExit(f'an install of snapshot {hdr.get("tag")} (components: {hdr.get("only") or "all"}) was '
                             f'interrupted in {self.tree.root}, and this checkout lists other entries. Check out that '
                             'snapshot and run the installer again to resume it (or with --rollback to undo it).')
        return rows

    def remove_temp(self, dparts, name):
        try:
            st = self.tree.lstat(dparts + (name,))
        except sf.UnsafePath:
            # temporary files are only ever made in real directories reached without symlinks: a symlink on the
            # way now means that directory was moved (with whatever it holds) by someone else; nothing to follow
            return 0
        if st is None or stat.S_ISDIR(st.st_mode):
            return 0
        self.tree.unlink(dparts, name)
        return 1

    def resume(self, hdr, recs):
        """Before a new run: remove the interrupted run's temporary files. Everything else is checked again by the
        new run (entries already right are left alone); the interrupted run's backups stay where they are."""
        rows = self.journal_rows(hdr)
        removed = 0
        for rec in recs:
            if 'c' in rec and rows[rec['c']]['t'] in ('f', 'h'):
                parts = sf.split(rows[rec['c']]['p'])
                removed += self.remove_temp(parts[:-1], rec.get('t') or f'.opencode-setup-{hdr["run"]}-{rec["c"]}.tmp')
            elif 'w' in rec:
                removed += self.remove_temp(sf.split(rec['w'])[:-1], rec['t'])
            elif 'b' in rec:
                original = rows[rec['a']]['p'] if 'a' in rec else rec['A']
                self.owned_backups.append(sf.split(original)[:-1] + (rec['b'],))
                self.moved.append(f'{rows[rec["a"]]["p"] if "a" in rec else rec["A"]} -> {rec["b"]} (interrupted run)')
        Journal.note(self.tree, {'op': 'resumed', 'by': self.run, 'temporary_files_removed': removed})
        Journal.archive(self.tree, hdr['run'], 'interrupted')
        log(f'resuming the install {hdr["run"]} that was interrupted: {removed} temporary files removed')

    def rollback(self, hdr, recs):
        """Undo an interrupted run, newest change first. Only what that run made is removed, and only while it is
        still what the run made (same content, same symlink target); conflicts are reported and left in place."""
        rows = self.journal_rows(hdr)
        # a rollback that was itself interrupted continues where it stopped: each finished step is noted
        first = next((k for k, r in enumerate(recs) if r.get('op') == 'rollback'), len(recs))
        changes, done = recs[:first], {r['k'] for r in recs[first:] if r.get('op') == 'undone'}
        Journal.note(self.tree, {'op': 'rollback', 'by': self.run})
        undone = 0
        jfd = Journal.append(self.tree)
        try:
            for k in reversed(range(len(changes))):
                if k in done:
                    continue
                before = len(self.problems)
                try:
                    undone += self.undo(hdr['run'], rows, changes[k])
                except (sf.UnsafePath, sf.TreeChanged, OSError) as e:
                    self.problems.append(f'not rolled back {changes[k]}: {e}')
                if len(self.problems) == before:
                    Journal.note(self.tree, {'op': 'undone', 'k': k}, jfd)
            os.fsync(jfd)
        finally:
            os.close(jfd)
        if self.problems:
            Journal.note(self.tree, {'op': 'rollback-incomplete', 'problems': len(self.problems)})
            log(f'rollback of {hdr["run"]}: {undone} changes undone, {len(self.problems)} left; the journal stays, '
                'so after fixing them run --rollback again')
            return False
        Journal.archive(self.tree, hdr['run'], 'rolledback')
        log(f'rollback of {hdr["run"]}: {undone} changes undone')
        return True

    def undo(self, run, rows, rec):
        t = self.tree
        if 'c' in rec:
            r = rows[rec['c']]
            parts = sf.split(r['p'])
            if r['t'] == 'd':
                st = t.lstat(parts)
                if st is not None and stat.S_ISDIR(st.st_mode):
                    try:
                        t.rmdir(parts[:-1], parts[-1])
                        return 1
                    except OSError as e:
                        if e.errno != errno.ENOTEMPTY:
                            raise
                        self.problems.append(f'{r["p"]}: directory made by the run is not empty now; left in place')
                return 0
            n = 0 if r['t'] == 'l' else self.remove_temp(parts[:-1], rec.get('t') or f'.opencode-setup-{run}-{rec["c"]}.tmp')
            st = t.lstat(parts)
            if st is None:
                return n
            if r['t'] == 'l':
                if stat.S_ISLNK(st.st_mode) and t.readlink(parts) == r['l']:
                    return int(t.unlink_if(parts[:-1], parts[-1], sf.ident(st)))
            elif stat.S_ISREG(st.st_mode):
                fd, fst = t.open_read(parts)
                try:
                    same = sf.ident(fst) == sf.ident(st) and fst.st_size == r['z'] and sha_fd(fd) == r['h']
                finally:
                    os.close(fd)
                if same:
                    return n + int(t.unlink_if(parts[:-1], parts[-1], sf.ident(st)))
            self.problems.append(f'{r["p"]}: changed after the interrupted run made it; left in place')
            return n
        if 'a' in rec or 'A' in rec:
            parts = sf.split(rows[rec['a']]['p'] if 'a' in rec else rec['A'])
            if t.lstat(parts[:-1] + (rec['b'],)) is None:
                return 0
            if t.lstat(parts) is not None:
                self.problems.append(f'{sf.join(parts)}: cannot put back {rec["b"]}, something is there now')
                return 0
            t.rename_noreplace(parts[:-1], rec['b'], parts[-1])
            return 1
        if 'm' in rec:
            parts = sf.split(rows[rec['m']]['p'])
            mode, mtime, ino = rec['o']
            st = t.lstat(parts)
            if st is None or st.st_ino != ino:
                return 0
            if stat.S_ISLNK(st.st_mode):
                t.utime_nofollow(parts, mtime)
                return 1
            fd = t.open_path(parts)
            try:
                if os.fstat(fd).st_ino != ino:
                    return 0
                t.guarded_meta(parts, fd, mode, mtime)
                return 1
            finally:
                os.close(fd)
        if 'D' in rec:
            parts = sf.split(rec['D'])
            st = t.lstat(parts)
            if st is not None and stat.S_ISDIR(st.st_mode):
                try:
                    t.rmdir(parts[:-1], parts[-1])
                    return 1
                except OSError as e:
                    if e.errno != errno.ENOTEMPTY:
                        raise
            return 0
        if 'w' in rec:
            parts = sf.split(rec['w'])
            n = self.remove_temp(parts[:-1], rec['t'])
            if rec.get('state') or rec.get('cache'):
                if parts[-1] == 'provisioned-secrets.json':
                    try:
                        old = json.loads(self.read_target(parts))
                    except FileNotFoundError:
                        return n
                    keep = [x for x in old if x.get('run') != run]
                    if keep != old:
                        self.write_state(parts[-1], (json.dumps(keep, ensure_ascii=False, indent=1) + '\n').encode())
                        n += 1
                return n
            st = t.lstat(parts)
            if st is not None and stat.S_ISREG(st.st_mode):
                fd, fst = t.open_read(parts)
                try:
                    same = sf.ident(fst) == sf.ident(st) and sha_fd(fd) == rec.get('h')
                finally:
                    os.close(fd)
                if same:
                    return n + int(t.unlink_if(parts[:-1], parts[-1], sf.ident(st)))
            return n
        return 0

    # ------------------------------------------------------------ verify
    def verify(self):
        bad = 0
        for r in self.rows:
            try:
                bad += self.verify_one(r)
            except sf.UnsafePath as e:
                self.problems.append(f'unsafe path {r["p"]}: {e}')
                bad += 1
            except (sf.TreeChanged, FileNotFoundError, NotADirectoryError) as e:
                self.problems.append(f'changed while verifying {r["p"]}: {e}')
                bad += 1
        log(f'verify: {len(self.rows)} entries, {bad} problems')
        for p in self.problems[:50]:
            log('  ', p)
        return bad == 0

    def verify_one(self, r):
        parts = sf.split(r['p'])
        st = self.tree.lstat(parts)
        if st is None:
            self.problems.append(f'missing {r["p"]}')
            return 1
        t, bad = r['t'], 0
        ok = ((t == 'd' and stat.S_ISDIR(st.st_mode)) or (t in ('f', 'h') and stat.S_ISREG(st.st_mode))
              or (t == 'l' and stat.S_ISLNK(st.st_mode)))
        if not ok:
            self.problems.append(f'wrong type {r["p"]}')
            return 1
        if t == 'l' and self.tree.readlink(parts) != r['l']:
            self.problems.append(f'link target {r["p"]}')
            bad += 1
        if t != 'l' and stat.S_IMODE(st.st_mode) != r['m']:
            self.problems.append(f'mode {r["p"]}: {oct(stat.S_IMODE(st.st_mode))} != {oct(r["m"])}')
            bad += 1
        if t in ('f', 'h'):
            same = False
            if st.st_size == r['z']:
                try:
                    fd, fst = self.tree.open_read(parts)
                except PermissionError:
                    fd = None
                if fd is not None:
                    try:
                        same = sf.ident(fst) == sf.ident(st) and sha_fd(fd) == r['h']
                    finally:
                        os.close(fd)
            if not same and self.adjusted_from(r):
                same = sha_of(self.base / r['p']) == self.adjusted_from(r)
            if not same:
                self.problems.append(f'content {r["p"]}')
                bad += 1
        return bad

    # ------------------------------------------------------------ this host's adjustments
    def adjusted(self):
        """Files the installer changed for this host on purpose (cloud models without the local GPU server):
        path -> {before, after, why}. --verify accepts the recorded result for these files."""
        if getattr(self, '_adjusted', None) is None:
            try:
                self._adjusted = {x['path']: x for x in json.loads(self.read_target(STATE + ('host-adjustments.json',)))}
            except (FileNotFoundError, ValueError, sf.UnsafePath):
                self._adjusted = {}
        return self._adjusted

    def adjusted_from(self, r):
        """What row r's file became when it was changed for this host, or None. Only a change made from the bytes this
        snapshot has counts: a file changed from an earlier snapshot's bytes is an old file, however it was changed."""
        x = self.adjusted().get(r['p'])
        return x['after'] if x and x.get('before') == r['h'] else None

    def captured_as(self, rel, now, record):
        """The captured bytes' hash to record for a file about to be changed: `now` where it still is as captured."""
        if getattr(self, '_captured', None) is None:
            self._captured = {r['p']: r['h'] for r in self.rows if r['t'] in ('f', 'h')}
        return now if self._captured.get(rel) == now else (record or {}).get('before', now)

    def kernel_is_fresh(self):
        """No protected Kernel state on this host. It is never in the snapshot: the canonical cutover made it on the
        machine itself (an original ledger migrated to writer floor 4, per-host bearers and grants), so a new host runs
        the Kernel plain."""
        return not self.exists(KERNEL_PROTECTED_HOST)

    def adjust_file(self, rel, change):
        """Rewrite one captured text file for this host. change(text) -> (new text, reasons). The result is recorded in
        host-adjustments.json, so --verify accepts it; `before` stays the captured bytes' hash however often the file
        is adjusted again."""
        try:
            text = self.read_target(sf.split(rel)).decode()
        except (FileNotFoundError, sf.UnsafePath):
            return False
        new, why = change(text)
        if new == text:
            return False
        before, after = hashlib.sha256(text.encode()).hexdigest(), hashlib.sha256(new.encode()).hexdigest()
        path = self.base / rel
        tmp = path.with_name('.' + path.name + '.host-adjust')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(path.lstat().st_mode))
        with os.fdopen(fd, 'w') as handle:
            handle.write(new)
        os.replace(tmp, path)
        first = self.captured_as(rel, before, self.adjusted().get(rel))
        record = [x for x in self.adjusted().values() if x['path'] != rel] + [{
            'path': rel, 'before': first, 'after': after, 'at': STAMP, 'why': '; '.join(why)}]
        self.write_state('host-adjustments.json', (json.dumps(record, ensure_ascii=False, indent=1) + '\n').encode())
        self._adjusted = None
        return True

    def relocate(self):
        """Rewrite, for this user, the text files the snapshot marked (`rl`: they name the old home path or
        /run/user/<old uid>), then reseal the files that record their sha256 (`seal`: release manifests, bindings).
        Each file is written once with its final bytes; host-adjustments.json records before/after so --verify and a
        later install accept them."""
        if not self.relocating:
            return
        self.phase('relocate')
        old, new = str(self.old_home), str(self.home)
        home_rx = re.compile(re.escape(old).encode() + rb'(?![A-Za-z0-9_.-])')
        run_rx = re.compile(rb'/run/user/' + str(self.snap['uid']).encode() + rb'(?![0-9])')
        user_rx = re.compile(rb'(user@)' + str(self.snap['uid']).encode() + rb'(\.service)')
        uid = str(os.getuid()).encode()

        def home(b):
            b = home_rx.sub(new.encode().replace(b'\\', rb'\\\\'), b)
            b = run_rx.sub(b'/run/user/' + uid, b)
            return user_rx.sub(rb'\g<1>' + uid + rb'\g<2>', b)

        rows = [r for r in self.rows if r['t'] in ('f', 'h') and (r.get('rl') or r.get('seal'))]
        base, final = {}, {}
        for r in rows:
            try:
                cur = self.read_target(sf.split(r['p']))
            except (FileNotFoundError, sf.UnsafePath):
                continue
            base[r['p']] = home(cur) if r.get('rl') else cur
        shamap = {}
        for r in rows:
            if r['p'] in base and not r.get('seal'):
                shamap[r['h']] = hashlib.sha256(base[r['p']]).hexdigest()
        for _ in range(64):  # a fixed point: manifests of manifests
            moved = False
            for r in rows:
                if not r.get('seal') or r['p'] not in base:
                    continue
                b = base[r['p']]
                for h in r['seal']:
                    if h in shamap and shamap[h] != h:
                        b = b.replace(h.encode(), shamap[h].encode())
                final[r['p']] = b
                after = hashlib.sha256(b).hexdigest()
                if shamap.get(r['h']) != after:
                    shamap[r['h']] = after
                    moved = True
            if not moved:
                break
        else:
            self.problems.append('relocation: resealing did not settle (a hash cycle); some manifests may be stale')
        for p, b in base.items():
            final.setdefault(p, b)
        records, n = dict(self.adjusted()), 0
        for r in rows:
            p = r['p']
            if p not in final:
                continue
            path = self.base / p
            cur = path.read_bytes()
            if final[p] == cur:
                continue
            if self.a.dry_run:
                n += 1
                continue
            self._replace_bytes(path, final[p])
            first = self.captured_as(p, hashlib.sha256(cur).hexdigest(), records.get(p))
            records[p] = {'path': p, 'before': first, 'after': hashlib.sha256(final[p]).hexdigest(), 'at': STAMP,
                          'why': f'relocated from {old} (uid {self.snap["uid"]}) to {new} (uid {os.getuid()})'
                                 + ('; resealed hashes of relocated files' if r.get('seal') else '')}
            n += 1
        if not self.a.dry_run and n:
            self.write_state('host-adjustments.json',
                             (json.dumps(list(records.values()), ensure_ascii=False, indent=1) + '\n').encode())
            self._adjusted = None
        log(f'relocated {n} files ({sum(1 for r in rows if r.get("seal"))} manifests resealed) for {new}')

    def _replace_bytes(self, path, data):
        """Replace a file's bytes keeping its mode; a read-only release directory is opened for the rename only."""
        d = path.parent
        dst = d.lstat()
        ro = not (dst.st_mode & stat.S_IWUSR)
        if ro:
            os.chmod(d, stat.S_IMODE(dst.st_mode) | stat.S_IWUSR)
        try:
            tmp = d / ('.' + path.name + '.relocate')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(path.lstat().st_mode))
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
            os.replace(tmp, path)
        finally:
            if ro:
                os.chmod(d, stat.S_IMODE(dst.st_mode))

    def adjust_for_this_host(self):
        """Changes to captured files that this host needs, recorded so --verify and later installs know they were made
        on purpose:
        - without the gpu-host profile there is no local model server: every role that names the local model gets
          the cloud model instead (zai-coding-plan GLM-5.3, the account `opencode auth login` signs in), unless
          --keep-local-model says the local model is reached another way (opencode-remote-pack forwards this
          machine's model to a remote it installed);
        - without the protected Kernel's state the Kernel runs plain: the Kernel plugin and the socket link point at
          cwk-plain.service, and SuperTask runs without its canonical (sandboxed, reviewed) mode, which needs that
          state.
        An install after the cause is gone (--with gpu-host, or the protected state made here) writes the captured
        files back and does not adjust them again."""
        fresh = self.kernel_is_fresh()
        protected = f'{self.home}/.local/state/cwk/protected/kernel.sock'
        plain = f'{self.home}/{KERNEL_PLAIN}/kernel.sock'

        def config(text):
            why = []
            if 'gpu-host' not in self.profiles and not getattr(self.a, 'keep_local_model', False):
                moved = re.sub(r'("providerID":\s*)"local-qwen-auto"(,\s*"(?:model|id)":\s*)"(?:qwen|qwen-27b|flash)"',
                               r'\1"zai-coding-plan"\2"glm-5.3"', text)
                # the captured config enables only the local model: turn the cloud model it falls back to on
                moved = re.sub(r'("glm-5\.3(?:-flash)?":\s*\{\s*)"disabled":\s*true,\s*', r'\1', moved)
                if moved != text:
                    why.append('no local model server on this host (gpu-host profile not installed): the default model, '
                               'Build, title and the visual reasoner use zai-coding-plan/glm-5.3')
                    log(f'cloud models: {text.count("local-qwen-auto") - moved.count("local-qwen-auto")} roles in '
                        'opencode.jsonc moved from the local model to zai-coding-plan/glm-5.3 (no gpu-host profile)')
                    text = moved
            if not (self.base / '.local/share/utp-unified').exists():
                off = re.sub(r'("security":\s*\{[^{}]*?"enabled":\s*)true', r'\1false', text, count=1)
                if off != text:
                    why.append('UTP (the security lab) is not part of this stack: the security MCP server is off')
                    text = off
            if fresh:
                changed = text.replace(f'"socket": "{protected}"', f'"socket": "{plain}"')
                changed = re.sub(r',\s*"canonical":\s*\{[^{}]*"socket":\s*"[^"]*/cwk/protected/supertask/scope\.sock"'
                                 r'[^{}]*\}', '', changed)
                if changed != text:
                    why.append('no protected Kernel state on this host (never in the snapshot): the Kernel plugin uses '
                               f'the plain daemon (cwk-plain.service, ~/{KERNEL_PLAIN}/kernel.sock) and SuperTask runs '
                               'without canonical mode')
                    log('Kernel: plain mode (no protected state on this host): the Kernel plugin and SuperTask point at '
                        'cwk-plain.service')
                    text = changed
            return text, why

        self.adjust_file('.config/opencode/opencode.jsonc', config)
        if not os.access('/mnt/storage', os.W_OK):
            self.adjust_file('.config/systemd/user/opencode-memory-backup.service', lambda text: (
                text.replace('--dest /mnt/storage/backups/opencode-memory', '--dest %h/.local/state/opencode-memory-backup/backups'),
                ['no writable /mnt/storage on this host: memory backups go to ~/.local/state/opencode-memory-backup/backups']))
        if fresh:
            self.adjust_file('.config/user-tmpfiles.d/cwk-kernel-socket.conf', lambda text: (
                text.replace(protected, plain),
                [f'no protected Kernel state on this host: the socket link points at the plain daemon (~/{KERNEL_PLAIN})']))

    def kernel_plain_unit(self):
        """On a host without the protected Kernel's state: the plain Kernel daemon as a user unit, with its own ledger
        and socket in ~/.local/state/cwk/plain and the revive command cwkd-protected uses on the snapshot's machine.
        Written only where nothing is yet; never on a host that has the protected state."""
        if not self.kernel_is_fresh() or self.a.dry_run:
            return
        home = str(self.home)
        revive = [f'{home}/.local/share/cwk/two-host/revive/cwk-revive.py', f'{home}/.local/bin/opencode']
        daemon = {'revive': {'opencode': ['/usr/bin/python3', '-I', revive[0], '--db', f'{home}/.local/share/opencode/opencode.db',
                                          '--directory', '{directory}', '--session', '{sessionID}', '--', revive[1], 'api',
                                          'GET', '/api/plugin', '--header', 'x-opencode-directory:{directory}']}}
        if not self.exists(revive[0][len(home) + 1:]):
            daemon = {'revive': {'opencode': [revive[1], 'api', 'GET', '/api/plugin', '--header',
                                              'x-opencode-directory:{directory}']}}
        if self.create_new(f'{KERNEL_PLAIN}/daemon.json', json.dumps(daemon, indent=1) + '\n'):
            log(f'Kernel: wrote ~/{KERNEL_PLAIN}/daemon.json')
        unit = '.config/systemd/user/cwk-plain.service'
        body = ('[Unit]\nDescription=Kernel daemon, plain mode (written by opencode-setup: this host has no protected '
                'Kernel state)\n\n[Service]\nType=simple\n'
                f'Environment=CWK_STATE_DIR=%h/{KERNEL_PLAIN}\nEnvironment=CWK_SOCKET=%h/{KERNEL_PLAIN}/kernel.sock\n'
                f'Environment=CWK_DAEMON_CONFIG=%h/{KERNEL_PLAIN}/daemon.json\n'
                'Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n'
                f'ExecStartPre=/usr/bin/install -d -m 700 %h/{KERNEL_PLAIN}\n'
                'ExecStart=%h/.local/share/cwk/current/cwkd\nRestart=on-failure\nRestartSec=2\n\n'
                '[Install]\nWantedBy=default.target\n')
        if self.create_new(unit, body, mode=0o644):
            log(f'Kernel: wrote {unit}')
        link = self.base / '.config/systemd/user/default.target.wants/cwk-plain.service'
        if not os.path.lexists(link):
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(self.base / unit, link)

    # ------------------------------------------------------------ system, docker, services
    def install_system(self):
        if not self.system_rows:
            return
        log('system files (sudo):')
        cmds = []
        me, mine = login_names()
        for r in self.system_rows:
            # a file the snapshot's own user group owned is owned by this user's group (any login name)
            group = r.get('group') or 'root'
            if group == self.snap.get('group', self.home.name):
                group = mine
            src = oc.SYSTEM_TREE / r['p'].lstrip('/')
            if self.relocating:
                data = src.read_bytes()
                moved = self.relocate_system_bytes(data)
                if moved != data:
                    tmpdir = Path(tempfile.mkdtemp(prefix='opencode-setup-system-'))
                    src = tmpdir / src.name
                    src.write_bytes(moved)
                    r['h_installed'] = hashlib.sha256(moved).hexdigest()
            cmds.append(['sudo', 'install', '-D', '-o', 'root', '-g', group, '-m', oct(r['m'])[2:], str(src), r['p']])
        # a system unit that runs as the snapshot's user: a drop-in names this user, the unit stays byte for byte
        drops = [] if me == self.snap.get('user', self.home.name) else user_dropins(self.system_rows, self.snap.get('user', self.home.name), me, mine)
        for path, body in drops:
            cmds.append(['sudo', 'sh', '-c', f'install -d -m 755 {shlex.quote(os.path.dirname(path))} && '
                         f'printf %s {shlex.quote(body)} > {shlex.quote(path)} && chmod 644 {shlex.quote(path)}'])
        afters = [r['after'] for r in self.system_rows if r.get('after')]
        if self.relocating:
            afters = [self.relocate_system_bytes(a.encode()).decode() for a in afters]
        if self.kernel_is_fresh():
            kept = [a for a in afters if 'cwkd-protected' not in a]
            if len(kept) != len(afters):
                # it would only fail there (no host.json); an install from before plain mode may have enabled it
                afters = kept + ['systemctl disable cwkd-protected.service 2>/dev/null; rm -f /etc/systemd/system/'
                                 'user@*.service.wants/cwkd-protected.service; systemctl daemon-reload; '
                                 'systemctl reset-failed cwkd-protected.service 2>/dev/null; true']
                log('  the protected Kernel is not enabled: this host has no protected Kernel state '
                    '(cwk-plain.service runs the Kernel instead)')
        if drops:
            afters = ['systemctl daemon-reload'] + afters
        # user units must keep running after logout and start at boot
        linger = ['sudo', 'loginctl', 'enable-linger', me]
        if self.a.dry_run:
            for c in cmds + [linger]:
                log('  would run', ' '.join(c))
            for c in afters:
                log('  would run sudo sh -c', repr(c))
            return
        run(linger, check=False)
        for c in cmds:
            row = next((r for r in self.system_rows if r['p'] == c[-1]), None)
            if row is not None and Path(c[-1]).exists() and sha_of(c[-1]) in (row['h'], row.get('h_installed')):
                continue
            run(c)
        for c in afters:
            run(['sudo', 'sh', '-c', c], check=False)

    def requalify_on_start(self):
        """Core pins the sha256 of /usr/bin/python3.12, node and their system libraries; any Ubuntu update of python3.12,
        libc6, zlib or expat would stop OpenCode until requalify-host.py ran. A drop-in runs it before every start of
        opencode.service and loads the pins it writes, so updates never leave the service refusing to start."""
        if self.a.dry_run:
            log('would install the requalify-on-start drop-in for opencode.service')
            return
        home = Path.home()
        src = oc.REPO / 'tools/requalify-host.py'
        if not src.exists():
            return  # the checks below report it
        tool = home / '.local/share/opencode-setup/requalify-host.py'
        tool.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, tool)
        tool.chmod(0o755)
        drop = home / '.config/systemd/user/opencode.service.d/60-requalify.conf'
        drop.parent.mkdir(parents=True, exist_ok=True)
        drop.write_text('[Service]\n# written by opencode-stack (tools/install.py): re-pin the code helper to this host before '
                        'every start (Ubuntu updates python3.12/libc)\n'
                        'ExecStartPre=-/usr/bin/python3 -I %h/.local/share/opencode-setup/requalify-host.py\n'
                        'EnvironmentFile=-%h/.config/environment.d/60-opencode-code-helper.conf\n')
        log(f'opencode.service re-pins the code helper to this host before every start ({drop})')

    def capabilities(self):
        """GIMP's, Kdenlive's and the media tools: built, tested and switched on here by the capability kernel, whose record
        belongs to one machine and is never in the snapshot. Needs the user's systemd (their programs run as its units)."""
        if self.a.dry_run or self.a.skip_services or not self.exists('.config/opencode/opencode.jsonc'):
            return
        if self.only and not self.only & {'capabilities', 'plugins'}:
            return
        tool = oc.REPO / 'tools/setup-capabilities.py'
        log('desktop program tools (GIMP, Kdenlive, media), built and tested on this machine:')
        r = subprocess.run([sys.executable, '-I', str(tool)], check=False)
        if r.returncode != 0:
            self.problems.append('some desktop program tools are not on (the reason is above): when it is dealt with, run '
                                 'python3 -I tools/setup-capabilities.py')

    def relocate_system_bytes(self, b):
        """/etc and /usr/local files for this user: home path, /run/user/<uid>, user@<uid>.service."""
        if not self.relocating:
            return b
        old_uid = str(self.snap['uid']).encode()
        b = re.sub(re.escape(str(self.old_home)).encode() + rb'(?![A-Za-z0-9_.-])', str(self.home).encode(), b)
        b = re.sub(rb'/run/user/' + old_uid + rb'(?![0-9])', b'/run/user/' + str(os.getuid()).encode(), b)
        return re.sub(rb'user@' + old_uid + rb'\.service', b'user@' + str(os.getuid()).encode() + b'.service', b)

    def install_docker(self, want):
        if not self.docker or not (self.docker.get('images') or self.docker.get('containers')):
            return
        if not shutil.which('docker'):
            self.problems.append('docker is not installed: the snapshot\'s containers need it')
            return
        log('docker:')
        # Snapshot images may be restored without tags. The default image list
        # omits those dangling images, causing an expensive reload on every run.
        have = subprocess.run(['docker', 'images', '--all', '-q', '--no-trunc'], capture_output=True, text=True).stdout.split()
        img = ('.cache', 'opencode-setup', 'docker')  # below the home tree: written like every other target file
        for i in self.docker['images']:
            if i['id'] in have:
                continue
            if self.a.dry_run:
                log(f'  would docker load {i["id"][:19]}')
                continue
            self.tree.dir(img, create=True, on_create=self.implied)
            name = f'{i["blob"]}.tar'
            try:
                fd, _ = self.tree.open_read(img + (name,))
                if sha_fd(fd) != i['blob']:
                    os.close(fd)
                    fd = None
            except (FileNotFoundError, sf.UnsafePath):
                fd = None
            if fd is None:
                pack = next(p for p in self.packs if i['blob'] in p['blobs'])
                pfd = self.pack_fds[pack['name']]
                os.lseek(pfd, 0, os.SEEK_SET)
                z = subprocess.Popen(['zstd', '-dc'], stdin=pfd, stdout=subprocess.PIPE)
                tmp = f'.opencode-setup-{self.run}-{secrets.token_hex(4)}.tmp'
                self.j.rec({'w': sf.join(img + (name,)), 't': tmp, 'cache': 1})
                fd = self.tree.create(img, tmp)
                try:
                    with tarfile.open(fileobj=z.stdout, mode='r|') as t:
                        for m in t:
                            if m.name.endswith(i['blob']):
                                src = t.extractfile(m)
                                h = hashlib.sha256()
                                for b in iter(lambda: src.read(CHUNK), b''):
                                    h.update(b)
                                    sf.write_all(fd, b)
                                if h.hexdigest() != i['blob']:
                                    raise ContentMismatch(f'docker image {i["blob"]}: content mismatch')
                                break
                        else:
                            raise SystemExit(f'docker image {i["blob"]} is not in {pack["name"]}')
                    self.tree.replace(img, tmp, name)
                except BaseException:
                    self.tree.unlink_if(img, tmp, sf.ident(os.fstat(fd)))
                    os.close(fd)
                    raise
                finally:
                    if z.poll() is None:
                        z.kill()
                    z.stdout.close()
                    z.wait()
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                run(['docker', 'load'], stdin=fd)  # reads the verified fd, not the path
            finally:
                os.close(fd)
        for n in self.docker['networks']:
            if subprocess.run(['docker', 'network', 'inspect', n['name']], capture_output=True).returncode == 0:
                continue
            cmd = ['docker', 'network', 'create', '--driver', n['driver']]
            if n['internal']:
                cmd.append('--internal')
            for c in n['ipam']:
                cmd += ['--subnet', c['Subnet']] + (['--gateway', c['Gateway']] if c.get('Gateway') else [])
            for k, v in n['options'].items():
                cmd += ['--opt', f'{k}={v}']
            for k, v in n['labels'].items():
                cmd += ['--label', f'{k}={v}']
            cmd.append(n['name'])
            if not self.a.dry_run:
                run(cmd)
        for v in self.docker['volumes']:
            if subprocess.run(['docker', 'volume', 'inspect', v['name']], capture_output=True).returncode == 0:
                continue
            cmd = ['docker', 'volume', 'create'] + [x for k, val in v['labels'].items() for x in ('--label', f'{k}={val}')]
            if not self.a.dry_run:
                run(cmd + [v['name']])
        for c in self.docker['containers']:
            if subprocess.run(['docker', 'inspect', c['name']], capture_output=True).returncode == 0:
                continue
            if not self.exists(c['env_file']):
                self.problems.append(f'container {c["name"]} not created: its env file {self.home / c["env_file"]} '
                                     '(a secret) is missing; copy secrets, then run tools/install.py --only memory --skip-system')
                continue
            args = [x.replace('@HOME@', str(self.home)) for x in c['create_args']]
            if not self.a.dry_run:
                run(['docker', 'create'] + args, stdout=subprocess.DEVNULL)

    def services(self):
        if not shutil.which('systemctl'):
            return
        if self.a.dry_run:
            log('would run systemctl --user daemon-reload')
            return
        run(['systemctl', '--user', 'daemon-reload'], check=False)
        if getattr(self, 'private_display_made', False):
            # an Xvfb started before its -auth file existed takes any client; restart it (its window manager is
            # PartOf it) and the agent screens, whose recorder holds the old connection. try-restart: only if running.
            run(['systemctl', '--user', 'try-restart', 'opencode-browser-private-display.service',
                 'opencode-agent-screens.service'], check=False)
        if self.a.start:
            # cgci-local, code-intelligence-gateway and opencode-media-upload-http are disabled since 2026-11-14
            # (simplification batch A): installed, not started. The engmem-local units are disabled since 2026-12-04
            # (engmem retired, Memory v2.5 is the only memory): installed, not started
            for unit in ('cwk-kernel-socket-link.service',
                         'opencode-browser-agent-bsk.service',
                         'opencode-browser-audio-pipewire.service', 'opencode-browser-audio-policy.service',
                         'opencode-browser-audio-pulse.service', 'opencode-browser-isolated-bsk.service',
                         'agy-native-provider.service', 'agy-gateway.service'):
                run(['systemctl', '--user', 'start', unit], check=False)
            # and every unit the snapshot enables (its wants links), so this list cannot fall behind the snapshot
            for unit in sorted({r['p'].rsplit('/', 1)[1] for r in self.rows
                                if r['p'].startswith('.config/systemd/user/') and '.wants/' in r['p']}):
                run(['systemctl', '--user', 'start', unit], check=False)
            if self.kernel_is_fresh():
                # the socket link may still name the protected socket from an earlier install: make it again
                run(['systemctl', '--user', 'restart', 'cwk-kernel-socket-link.service'], check=False)
                run(['systemctl', '--user', 'start', 'cwk-plain.service'], check=False)
            else:
                run(['sudo', 'systemctl', 'start', 'cwkd-protected.service'], check=False)

    # ------------------------------------------------------------ report
    def exists(self, rel):
        try:
            return self.tree.lstat(sf.split(rel)) is not None
        except (sf.UnsafePath, sf.TreeChanged):
            return False

    def report(self):
        missing_secrets = [s['path'] for s in self.comps.get('secrets', []) if not self.exists(s['path'])]
        missing_state = [s['path'] for s in self.comps.get('state', [])
                         if not s['path'].startswith('docker-volume:') and not self.exists(s['path'])]
        log('')
        log(f'files: {self.counts["written"]} written, {self.counts["linked"]} hard links, {self.counts["present"]} '
            f'already present ({self.counts["meta"]} with mode/mtime fixed)')
        if self.moved:
            log(f'moved aside ({len(self.moved)}):')
            for m in self.moved[:20]:
                log('  ', m)
        if self.problems:
            log('problems:')
            for p in self.problems:
                log('  ', p)
        if self.provisioned:
            log('so that the configuration loads, these secrets were stood in for (replace them with the real ones):')
            for x in self.provisioned:
                log(f'   {x["path"]}: {x["kind"]}')
        if missing_secrets:
            log(f'secrets not on this machine yet ({len(missing_secrets)}), see docs/SECRETS.md:')
            for s in missing_secrets:
                log('  ', s)
        if missing_state:
            log(f'state not on this machine yet ({len(missing_state)}) - fine for a fresh start except where noted in README:')
            for s in missing_state:
                log('  ', s)
        if missing_secrets or missing_state:
            log('copy them from the old machine:  tools/pull-from-old-machine.sh OLD-HOST')
        if self.left_out:
            log(f'left out ({len(self.left_out)}), add with --with PROFILE: '
                + ', '.join(f'{cid} [{profile}]' for cid, profile in sorted(self.left_out.items())))

    # ------------------------------------------------------------ main
    def main(self):
        self.preflight()
        packs, want = self.needed_packs()
        readonly = self.a.verify or self.a.dry_run
        if readonly and not self.base.is_dir():
            log(f'{self.base} does not exist' + ('' if self.a.verify else ': everything would be written'))
            sys.exit(1 if self.a.verify else 0)
        try:
            self.tree = sf.Tree(self.base, create=not readonly)
        except (sf.UnsafePath, sf.TreeChanged) as e:
            log(f'stopped: {e}')
            sys.exit(EXIT_UNSAFE)
        try:
            try:
                if readonly:
                    sys.exit(self.main_readonly(packs, want))
                self.lock(exclusive=True)
                pending = Journal.load(self.tree)
                if self.a.rollback:
                    if pending is None:
                        log(f'nothing to roll back: no interrupted install in {self.tree.root}')
                        return
                    ok = self.rollback(*pending)
                    self.report()
                    sys.exit(0 if ok else 1)
                if pending:
                    self.resume(*pending)
                self.j = Journal(self.tree, self.run, {
                    'pid': os.getpid(), 'at': STAMP, 'tag': self.snap.get('tag'), 'only': self.a.only or '',
                    'rows': fingerprint(self.rows), 'n': len(self.rows), 'root': self.tree.root})
                try:
                    self.fetch(packs)
                    self.install_files(want)
                    self.relocate()
                    self.provision_missing_secrets()
                    self.provision_private_display()
                    self.adjust_for_this_host()
                    self.kernel_plain_unit()
                    sf.syncfs(self.tree.root_fd)
                    self.phase('verify')
                    self.tree.reset()  # verify what the paths lead to now, not the directories pinned while writing
                    ok = self.verify()
                    if not self.root:
                        self.phase('system')
                        if not self.a.skip_system:
                            self.install_system()
                        if not self.a.skip_docker:
                            self.install_docker(want)
                        if not self.a.skip_services:
                            self.services()
                        self.requalify_on_start()
                        log('code helper host qualification:')
                        r = subprocess.run([sys.executable, '-I', str(oc.REPO / 'tools/requalify-host.py')], check=False)
                        if r.returncode != 0:
                            self.problems.append('tools/requalify-host.py failed; OpenCode may refuse to start on this host')
                        self.capabilities()
                        log('agent browser pairing:')
                        r = subprocess.run([sys.executable, '-I', str(oc.REPO / 'tools/pair-browser.py'), '--check'],
                                           check=False, stdout=subprocess.DEVNULL)
                        if r.returncode == 2:  # files consistent; only a running agent browser can prove the pairing
                            log('  paired by its files; live state unverified until the agent browser runs')
                        elif r.returncode != 0:
                            self.problems.append('agent browser not paired on this machine: after logging in to the desktop, '
                                                 'run python3 -I tools/pair-browser.py (tier1-browser refuses pages until then)')
                except (sf.UnsafePath, sf.TreeChanged) as e:
                    self.j.rec({'op': 'abort', 'why': str(e)})
                    log(f'stopped: {e}\nCleanup of the change in progress was attempted. The run is recorded in '
                        f'{sf.join(STATE + (Journal.ACTIVE,))}. Inspect its effects before resuming or using --rollback.')
                    self.report()
                    sys.exit(EXIT_UNSAFE)
                except OSError as e:
                    self.j.rec({'op': 'abort', 'why': repr(e)[:500]})
                    log(f'stopped: {e}\nThe run is recorded in {sf.join(STATE + (Journal.ACTIVE,))}: run the installer '
                        'again to resume it, or with --rollback to undo it.')
                    self.report()
                    sys.exit(1)
                except BaseException as e:
                    if self.j.fd is not None:
                        self.j.rec({'op': 'abort', 'why': repr(e)[:500]})
                    raise
                self.j.close('ok' if ok and not self.problems else 'problems')
            except Locked as e:
                log(str(e))
                sys.exit(EXIT_LOCKED)
            except (sf.UnsafePath, sf.TreeChanged) as e:
                log(f'stopped: {e}')
                sys.exit(EXIT_UNSAFE)
            except ContentMismatch as e:
                raise SystemExit(str(e)) from None
            except OSError as e:  # taking the lock, reading or archiving the journal, resuming, rolling back
                log(f'stopped: {e}')
                sys.exit(1)
            self.report()
            if self.problems:
                sys.exit(1)
        finally:
            self.close_packs()
            for t in self.trees:
                t.close()
            if self.lock_fd is not None:
                os.close(self.lock_fd)
            self.tree.close()

    def main_readonly(self, packs, want):
        try:
            locked = self.lock(exclusive=False)
        except Locked as e:
            log(str(e))
            return EXIT_LOCKED
        except sf.UnsafePath as e:
            self.problems.append(f'install lock: {e}')
            locked = False
        try:
            pending = Journal.load(self.tree)
        except sf.UnsafePath as e:
            self.problems.append(f'install journal: {e}')
            pending = None
        if self.a.verify:
            ok = self.verify()
            if pending:
                log(f'an install ({pending[0].get("run")}, {pending[0].get("at")}) was interrupted here: run the '
                    'installer again to resume it, or with --rollback to undo it')
                ok = False
            if locked is None and self.install_started():
                log('an install of this target started while it was being verified; verify again when it has finished')
                return EXIT_LOCKED
            return 0 if ok and not self.problems else 1
        self.fetch(packs)
        self.install_files(want)
        if not self.root:
            if not self.a.skip_system:
                self.install_system()
            if not self.a.skip_docker:
                self.install_docker(want)
            if not self.a.skip_services:
                self.services()
        self.report()
        return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--only')
    ap.add_argument('--with', dest='with_', metavar='PROFILES')
    ap.add_argument('--packs')
    ap.add_argument('--target-root')
    ap.add_argument('--as-home', help='with --target-root: install as if for this home path (relocation test)')
    ap.add_argument('--skip-system', action='store_true')
    ap.add_argument('--skip-docker', action='store_true')
    ap.add_argument('--skip-services', action='store_true')
    ap.add_argument('--start', action='store_true', help='start the services after installing')
    ap.add_argument('--keep-local-model', action='store_true',
                    help='keep the roles that name the local model without the gpu-host profile (the model '
                         'is reached another way: opencode-remote-pack forwards it to a remote it installed)')
    ap.add_argument('--verify', action='store_true')
    ap.add_argument('--rollback', action='store_true', help='undo an interrupted install instead of resuming it')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    if a.target_root:
        a.skip_system = a.skip_docker = a.skip_services = True
    if sum(map(bool, (a.verify, a.rollback, a.dry_run))) > 1:
        ap.error('--verify, --rollback and --dry-run exclude each other')
    Installer(a).main()


if __name__ == '__main__':
    main()
