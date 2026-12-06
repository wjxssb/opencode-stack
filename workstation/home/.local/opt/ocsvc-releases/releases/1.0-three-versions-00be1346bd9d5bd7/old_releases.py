#!/usr/bin/env python3
"""Keeps only the OpenCode version in use and the two it can go back to.

A Core go-live (`ocsvc update … -- python3 work/<package>/ops/activate_*.py`) leaves the new version twice, 6.5 GiB each: installed in
~/.local/share/opencode-runtime/releases, and the staged copy it was installed from in work/<package>/build/runtime-releases. Nothing
removed either: 93 were cleared by hand on 2026-11-09, 22 on 11-19, 5 on 11-20, and 12 with 43 staged copies on 11-24.

  old_releases.py list [--brief]                             what is there, and what the rule would keep and remove; changes nothing
  old_releases.py after --id ID --since T --before RELEASE   started by `ocsvc update` beside the update: waits until update ID has ended
  old_releases.py prune --authorize "user:…"                 the same rule now, by hand (no limit on how many go)

The rule. Three installed versions stay: the one `current` leads to and the service runs, the one that was built on, and the one that was
built on. An activation refuses a version that was not built on the one in use, so this is what `--back` of the last two go-lives goes to;
what each was built on is in its own remote-ssh-stage.json, which never changes. An installed version goes when it was made before all three
and was not built on one of them. One made later, such as a version that was rolled back, stays until three newer ones have taken its place.
Of the staged copies in the packages the one of the version in use stays (its activator reads it when it is installed again after a
rollback); a copy of one of the two others goes, because it is installed (the note left in its place says how to put it back), and so does a
copy made before all three and not built on one of them. What was made later is a candidate and stays.

`after` runs the rule once for its update, and only when that update passed, `current` led to another version when it ended, and still does
when the service has settled; and that one was built on the version that was in use before, or on one which that goes back to. A step back
removes nothing. Neither does a version that was built on any other; that is remembered, and its way back counts as not known from then on.
Nothing is removed when one of the three is not known, not there, or not as released (every file it lists is read: size, digest, mode; every
link; and its own name), when the service runs another program or cannot be asked, when an update is running, when more than LIMIT installed
versions or COPY_LIMIT staged copies would go at once, or when this file is no longer the installed one. A version with a file `<name>.keep`
beside it stays (the file says why).

Only a folder of exactly this shape is ever removed: remote-ssh-<64 hex digits> directly in the releases folder, or in
work/<package>/build/runtime-releases; reached through no symbolic link, the caller's, on the file system of the folder it lies in, no mount
in it, holding ssh-release-manifest.json and libexec/opencode; its name (which is a digest and means nothing else) in no process's program,
folder, command line, open or mapped files, in no shell's environment, and in none of the places programs are started from (PLACES). All of
it is looked at again right before the removal, and who uses it once more when it has been renamed aside: then it gets its name back. What is
decided is on disk in old-releases.jsonl before the first removal, and every removal before the next. A run that is stopped leaves no half a
version under its name: the next one that may remove something gives its name back to a whole one and takes a half one away.
"""
import argparse
import datetime
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get('HOME') or Path.home())
RUNTIME = HOME / '.local/share/opencode-runtime'
RELEASES = RUNTIME / 'releases'
CURRENT = RUNTIME / 'current'
WORK = HOME / 'opencode/work'
STATE = HOME / '.local/state/ocsvc'
HISTORY = STATE / 'update-history.jsonl'
RECEIPTS = STATE / 'old-releases.jsonl'
LINK = HOME / '.local/opt/ocsvc-releases/old_releases.py'
SELF = os.path.realpath(__file__)      # taken once: the link this is started through may lead elsewhere later
UNIT = 'opencode.service'
MANIFEST = 'ssh-release-manifest.json'
STAGE = 'remote-ssh-stage.json'
NAME = re.compile(r'remote-ssh-[0-9a-f]{64}')
ASIDE = re.compile(r'\.removing-(remote-ssh-[0-9a-f]{64})-\d+')
NOTE = re.compile(r'removed-remote-ssh-[0-9a-f]{64}\.json')     # (not remote-ssh-…: what looks for versions by that name does not find it)
LIMIT = 3                 # an automatic run that would remove more installed versions than this removes nothing
COPY_LIMIT = 4            # and the same for staged copies
WAIT = 3 * 3600           # how long `after` waits for the update to end, and for another one to be over
SETTLE = 150              # how long it lets the restarted service settle
POLL = 5
TEXT_MAX = 4 << 20        # larger files in the places programs are started from are not read
# (folder or file, how many levels below it, what is read of its files: '' everything, None nothing (links only), else the endings)
PLACES = [(HOME / '.local/bin', 1, ''), (HOME / '.opencode/bin', 1, ''), (HOME / 'opencode', 0, None), (RUNTIME, 0, None), (HOME / '.local/opt', 3, ''),
          (HOME / '.config/systemd/user', 2, ''), (HOME / '.local/share/systemd/user', 2, ''), (HOME / '.config/environment.d', 0, ''), (HOME / '.config/autostart', 1, ''), (HOME / '.local/share/applications', 1, ''),
          (HOME / '.bashrc', 0, ''), (HOME / '.profile', 0, ''), (HOME / '.bash_profile', 0, ''), (HOME / '.bash_aliases', 0, ''), (HOME / '.zshrc', 0, ''),
          (HOME / '.config/opencode', 1, ('.json', '.jsonc', '.js', '.mjs', '.ts', '.py', '.sh')), (HOME / '.local/state/cwk', 1, ('.json',)), (Path('/etc/systemd/system'), 2, ''), (Path('/usr/local/bin'), 1, '')]
# Programs that start others by name: what they find that way is in their environment. Of any other program it says only where it came from.
SHELLS = {'sh', 'dash', 'bash', 'zsh', 'fish', 'ksh', 'busybox', 'tmux', 'screen'}
# What an update can end in without anything being wrong.
HARMLESS = ('installed no other version', 'the update ended', 'is a step back', 'already done', 'this update did not install')
COMMAND = f'python3 {LINK}'


# ---- small things
def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def gb(n):
    return f'{n / 1e9:.1f} GB'


def say(text):
    print(text.encode('utf-8', 'backslashreplace').decode())


def short(name):
    return name[:23]


def identity(st):
    return [st.st_dev, st.st_ino]


def plain(path):
    """The bytes of an ordinary file. A pipe put in its place would hold the reader for ever."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, 'not an ordinary file')
        out = []
        while block := os.read(fd, 1 << 20):
            out.append(block)
        return b''.join(out)
    finally:
        os.close(fd)


def pass_over(error):
    """A process that has ended, a file that cannot be read: passed over. What would hide them all is not."""
    if error.errno in (errno.EMFILE, errno.ENFILE, errno.ENOMEM):
        raise error


def lines(path):
    """The JSON objects of a file of lines. A line is what ends with \\n: a user's words may hold other line separators."""
    try:
        text = path.read_text(errors='replace')
    except OSError:
        return []
    out = []
    for line in text.split('\n'):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def record(entry):
    """One line, on disk when this returns; a line an earlier run could not finish does not swallow it."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(RECEIPTS, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        end = os.fstat(fd).st_size
        data = (b'\n' if end and os.pread(fd, 1, end - 1) != b'\n' else b'') + (json.dumps(entry) + '\n').encode()
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    finally:
        os.close(fd)


def moment(text):
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


# ---- which version is in use, and what it was built on
def version_of(path):
    """The name of the installed version a path is, or None."""
    path = Path(os.path.realpath(path))
    return path.name if path.parent == RELEASES and NAME.fullmatch(path.name) else None


def current():
    return version_of(CURRENT) if os.path.lexists(CURRENT) else None


def systemctl(*args):
    """What it says, or None when it cannot be asked."""
    try:
        run = subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return run.stdout.strip() if run.returncode == 0 else None


def not_running(name):
    """Why the service does not run this version, or None."""
    pid = systemctl('show', UNIT, '-p', 'MainPID', '--value')
    if pid is None:
        return 'the service cannot be asked'
    if not re.fullmatch(r'[1-9]\d*', pid):
        return 'the service is not running'
    try:
        program = os.readlink(f'/proc/{pid}/exe')
    except OSError:
        return 'what the service runs cannot be told'
    return None if program == str(RELEASES / name / 'libexec/opencode') else f'the service runs {program}'


def updating():
    """'an update is running', or why that cannot be told; '' when none is."""
    said = systemctl('list-units', 'ocsvc-update-*.service', '--no-legend', '--plain')
    return 'whether an update is running cannot be asked' if said is None else 'an update is running' if said else ''


def stage(path):
    try:
        out = json.loads(plain(Path(path) / STAGE))
        return out if isinstance(out, dict) else {}
    except (OSError, ValueError):
        return {}


def built_on(path):
    """The name of the version this one was built on, as its own stage file says; or None. The words of that file, no link followed: a path
    such as …/current would mean another version later."""
    base = stage(path).get('base')
    release = base.get('release') if isinstance(base, dict) else None
    found = Path(release) if isinstance(release, str) else Path()
    return found.name if found.parent == RELEASES and NAME.fullmatch(found.name) else None


def installed_over(name):
    """The version this one was installed over, if that is not the one it was built on (`odd`); or None."""
    return next((row.get('over') for row in reversed(lines(RECEIPTS)) if row.get('phase') == 'odd' and row.get('version') == name), None)


def came_after(name):
    """The version `--back` of this one goes to: the one it was built on, unless it was installed over another one; or None."""
    return None if installed_over(name) else built_on(RELEASES / name)


def came_before(name):
    """Every version this one goes back to, one after another, as far as it can be followed."""
    out = []
    while (name := built_on(RELEASES / name)) and name not in out:
        out.append(name)
    return out


def label(v):
    """How a person knows it: the number at the end of its version, and the start of its name."""
    core = stage(v['path']).get('core')
    found = re.search(r'\.\d{8}\.(\d+(?:\.\d+)+)$', str(core.get('version'))) if isinstance(core, dict) else None
    return f"{found[1]} ({short(v['name'])})" if found else short(v['name'])


# ---- the versions
def why_not(path):
    """Why this folder is not one the rule may remove, or None."""
    path = Path(path)
    try:
        st = os.lstat(path)
        parent = os.lstat(path.parent)
    except OSError as error:
        return f'cannot be looked at ({error.strerror})'
    if stat.S_ISLNK(st.st_mode) or os.path.realpath(path) != str(path):
        return 'reached through a symbolic link'
    if not stat.S_ISDIR(st.st_mode):
        return 'not a folder'
    if st.st_uid != os.getuid():
        return 'belongs to another user'
    if st.st_dev != parent.st_dev:
        return 'on another file system than the folder it lies in'
    for need in (MANIFEST, 'libexec/opencode'):
        try:
            if not stat.S_ISREG(os.lstat(path / need).st_mode):
                return f'its {need} is not a plain file'
        except OSError:
            return f'it holds no {need}'
    if os.lstat(path / MANIFEST).st_mtime > time.time() + 3600:
        return 'its time is in the future'
    return holds_mount(path)


def mounted():
    """Every mount point, as the kernel names them."""
    out = []
    try:
        with open('/proc/self/mountinfo', errors='replace') as stream:
            for line in stream:
                out.append(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4]))
    except (OSError, IndexError):
        pass
    return out


def holds_mount(path):
    return next((f'holds a mount ({m})' for m in mounted() if m == str(path) or m.startswith(f'{path}/')), None)


def look(path, kind, package=None):
    """One version folder as the rule sees it."""
    st = os.lstat(path)
    held, note = Path(f'{path}.keep'), None
    if os.path.lexists(held):
        try:
            note = plain(held).decode(errors='replace').strip()[:200] or 'kept'
        except OSError:
            note = 'kept'
    made = os.lstat(path / MANIFEST).st_mtime_ns
    return {'name': path.name, 'path': str(path), 'kind': kind, 'package': package, 'made_ns': made, 'made': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(made / 1e9)), 'identity': identity(st),
            'on': built_on(path), 'keep': note, 'verdict': None}


def folders():
    """Where versions lie: the releases folder, and the build folder of every package."""
    yield RELEASES, 'installed', None
    try:
        names = sorted(os.listdir(WORK))
    except OSError:
        return
    for name in names:
        place = WORK / name / 'build/runtime-releases'
        try:
            if os.path.realpath(place) == str(place) and place.is_dir():
                yield place, 'copy', name
        except OSError:
            continue


def find():
    """(installed versions, staged copies, what lies there and is not for the rule, folders an earlier run has begun to remove)"""
    installed, copies, apart, begun = [], [], [], []
    for place, kind, package in folders():
        try:
            names = sorted(os.listdir(place))
        except OSError as error:
            apart.append({'path': str(place), 'why': f'cannot be looked into ({error.strerror})'})
            continue
        for name in names:
            path = place / name
            if ASIDE.fullmatch(name):
                begun.append(path)
                continue
            if not NAME.fullmatch(name):
                if not name.endswith('.keep') and not NOTE.fullmatch(name):
                    apart.append({'path': str(path), 'why': 'not the name of a version'})
                continue
            reason = why_not(path)
            if reason:
                apart.append({'path': str(path), 'why': reason})
                continue
            try:
                (installed if kind == 'installed' else copies).append(look(path, kind, package))
            except OSError as error:
                apart.append({'path': str(path), 'why': f'cannot be looked at ({error.strerror})'})
    for group in (installed, copies):
        group.sort(key=lambda v: (v['made_ns'], v['path']), reverse=True)
    return installed, copies, apart, begun


def size(path):
    """What its manifest says its files hold; 0 when that cannot be read."""
    try:
        return sum(f['size'] for f in json.loads(plain(Path(path) / MANIFEST))['files'])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def changed(path, name=None):
    """What is not as released in this version, or None: every file it lists by size, digest and mode, every link, and its name, which is the
    digest of that list. (A file that is there and not listed does not matter to a way back.)"""
    path = Path(path)
    try:
        manifest = json.loads(plain(path / MANIFEST))
        files, links = manifest['files'], manifest['symlinks']
        body = json.dumps({k: v for k, v in manifest.items() if k != 'digest'}, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        if (name or path.name) != 'remote-ssh-' + hashlib.sha256(body.encode()).hexdigest():
            return 'its list is not the one its name is the digest of'
        if 'libexec/opencode' not in {f['path'] for f in files}:
            return 'its list names no libexec/opencode'
        for item in links:
            if os.readlink(path / item['path']) != item['target']:
                return f"{item['path']} leads elsewhere"
        for item in files:
            fd = os.open(path / item['path'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size != item['size']:
                    return f"{item['path']} has another size"
                if stat.S_IMODE(st.st_mode) != item['mode']:
                    return f"{item['path']} has another mode"
                digest = hashlib.sha256()
                while block := os.read(fd, 1 << 20):
                    digest.update(block)
                if digest.hexdigest() != item['sha256']:
                    return f"{item['path']} is not what was released"
                try:     # reading 6.5 GiB would leave them in memory in place of what the machine is working with
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
            finally:
                os.close(fd)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f'{type(error).__name__}: {error}'[:160]
    return None


# ---- who uses them
def says(path, endings):
    """What a place programs are started from says: a link where it leads, a file what it holds (a link to a file both)."""
    text = f'{os.readlink(path)}\n{os.path.realpath(path)}\n' if os.path.islink(path) else ''
    try:
        if endings is not None and (not endings or path.endswith(endings)) and os.stat(path).st_size <= TEXT_MAX:
            text += plain(path).decode(errors='replace')
    except OSError as error:
        pass_over(error)
    return text


def started_from():
    """(where, text) of the places programs are started from."""
    for top, depth, endings in PLACES:
        stack = [(str(top), 0)] if os.path.isdir(top) else []
        if not stack and os.path.lexists(top):
            yield str(top), says(str(top), endings)
        while stack:
            folder, level = stack.pop()
            try:
                entries = list(os.scandir(folder))
            except OSError as error:
                pass_over(error)
                continue
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        yield entry.path, says(entry.path, endings)
                    elif level < depth:
                        stack.append((entry.path, level + 1))
                except OSError as error:
                    pass_over(error)


def pids():
    return [pid for pid in os.listdir('/proc') if pid.isdigit() and int(pid) != os.getpid()]


def processes():
    """(pid, text) of every process: its program, folder, command line, mapped and open files, and a shell's environment, as far as this user
    can see."""
    for pid in pids():
        text, program = [], ''
        for what in ('exe', 'cwd', 'root'):
            try:
                text.append(os.readlink(f'/proc/{pid}/{what}'))
            except OSError as error:
                pass_over(error)
                continue
            if what == 'exe':
                program = os.path.basename(text[-1].removesuffix(' (deleted)'))
        for what in ('cmdline', 'maps', *(['environ'] if program in SHELLS else [])):
            try:
                with open(f'/proc/{pid}/{what}', 'rb') as stream:
                    text.append(stream.read().replace(b'\0', b'\n').decode(errors='replace'))
            except OSError as error:
                pass_over(error)
        try:
            for fd in os.listdir(f'/proc/{pid}/fd'):
                try:
                    text.append(os.readlink(f'/proc/{pid}/fd/{fd}'))
                except OSError as error:
                    pass_over(error)
        except OSError as error:
            pass_over(error)
        yield pid, '\n'.join(text)


def who_names(marks):
    """mark -> the process or the start file that has all its words in its text."""
    marks, found = set(marks), {}
    for source in (((f'process {pid}', text) for pid, text in processes()), started_from()):
        for where, text in source:
            for mark in marks - found.keys():
                if all(word in text for word in mark):
                    found[mark] = where
    return found


def words(name, twin):
    """What gives a user away: the name, wherever it stands. A staged copy of a version that stays installed is used where the folder of such
    copies is named as well: the version itself may well be in use."""
    return (name, 'runtime-releases') if twin else (name,)


def users(versions):
    """path -> who uses that version."""
    marks = {v['path']: words(v['name'], v.get('twin')) for v in versions}
    found = who_names(marks.values()) if marks else {}
    return {path: found[mark] for path, mark in marks.items() if mark in found}


# ---- the rule
def decide(installed, copies, newest=None):
    """Sets `verdict` on every version and copy. Returns (the three that stay, what goes, why nothing can go). `newest`: the version in use."""
    by = {v['name']: v for v in installed}
    three, missing = [], None
    name = current() if newest is None else newest
    for what in ('the version in use', 'the version it can go back to', 'the version after that'):
        if name is None:
            missing = f'{what} is not known'
        elif name not in by:
            missing = f'{what}, {short(name)}, is not installed'
        elif by[name] in three:
            missing = f'{what}, {short(name)}, is already one of the others'
        if missing:
            break
        three.append(by[name])
        name = came_after(name)
    if missing:
        for v in installed + copies:
            v['verdict'] = 'stays'
        return three, [], missing
    return three, judge(installed, copies, [v['name'] for v in three], min(v['made_ns'] for v in three)), None


def judge(installed, copies, names, oldest):
    """Sets `verdict` and returns what goes. `names`: the versions that stay, the one in use first (None: it is not there yet); `oldest`: when
    the oldest of them was made."""
    by = {v['name']: v for v in installed}
    for v in installed + copies:
        if v['kind'] == 'installed' and v['name'] in names:
            v['verdict'] = 'in use' if v['name'] == names[0] else 'way back'
        elif v['kind'] == 'copy' and v['name'] == names[0]:
            v['verdict'] = 'in use'
        elif v['keep']:
            v['verdict'] = 'kept'
        elif v['kind'] == 'copy' and v['name'] in names:
            v['verdict'], v['twin'] = 'goes', by[v['name']]['path']
        else:
            v['verdict'] = 'goes' if v['made_ns'] < oldest and (v['on'] is None or v['on'] not in names) else 'newer'
    return [v for v in installed + copies if v['verdict'] == 'goes']


def many(going):
    """(installed versions, staged copies) among them, and whether that is too many for one automatic run."""
    count = [len([v for v in going if v['kind'] == kind]) for kind in ('installed', 'copy')]
    return *count, count[0] > LIMIT or count[1] > COPY_LIMIT


def sweep(path):
    """Takes a folder away that has been renamed aside; folders its owner cannot write to are opened for the owner first."""
    stack = [str(path)]
    while stack:
        folder = stack.pop()
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode):
            continue
        if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) & 0o700 != 0o700:
            os.chmod(folder, stat.S_IMODE(st.st_mode) | 0o700)
        stack += [entry.path for entry in os.scandir(folder) if entry.is_dir(follow_symlinks=False)]
    shutil.rmtree(path)


def leave_note(v):
    """In the place of a staged copy of an installed version: how to put it back."""
    path = Path(v['path']).with_name(f"removed-{v['name']}.json")
    try:
        temporary = path.with_name(f'.{path.name}.{os.getpid()}')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps({'removed': now(), 'version': v['name'], 'why': 'it is installed', 'to_put_it_back': f"cp -aT {shlex.quote(v['twin'])} {shlex.quote(v['path'])}"}, indent=1) + '\n')
        os.replace(temporary, path)
    except OSError:
        pass


def remove(v, three):
    """Removes one version, after looking at it and at the three that stay once more. Returns why not, or None."""
    path = Path(v['path'])
    reason = why_not(path)
    if reason:
        return reason
    if identity(os.lstat(path)) != v['identity'] or os.lstat(path / MANIFEST).st_mtime_ns != v['made_ns']:
        return 'it changed since it was looked at'
    if os.path.lexists(f'{path}.keep'):
        return 'kept by its .keep file'
    if current() != three[0]['name']:
        return 'another version is in use now'
    for other in three:
        if v['path'] == other['path']:
            return 'it is one of the three'
        try:
            if identity(os.lstat(other['path'])) != other['identity']:
                return f"{other['path']} is no longer what was checked"
        except OSError:
            return f"{other['path']} is not there any more"
    if v.get('twin'):
        try:
            if plain(path / MANIFEST) != plain(Path(v['twin']) / MANIFEST):
                return f"it is not the same as the installed {v['twin']}"
        except OSError as error:
            return f'{type(error).__name__}: {error.strerror}'
    who = users([v]).get(v['path'])
    if who:
        return f'in use: {who}'
    reason = updating()
    if reason:
        return reason
    aside = path.with_name(f'.removing-{path.name}-{os.getpid()}')
    try:
        os.rename(path, aside)
        reason = None if identity(os.lstat(aside)) == v['identity'] else 'another folder took its place'
        who = None if reason else users([v]).get(v['path'])     # (its new name holds the old one)
        if reason or who:     # started in the moment between: it gets its name back
            os.rename(aside, path)
            return reason or f'in use: {who}'
        sweep(aside)
    except OSError as error:
        return f'{type(error).__name__}: {error}'[:200] + (f' (what is left: {aside})' if os.path.lexists(aside) else '')
    if v.get('twin'):
        leave_note(v)
    return None


def named(path):
    """The place of what was renamed aside."""
    return path.with_name(ASIDE.fullmatch(path.name)[1])


def put_back(begun):
    """Gives its name back to what a stopped run had renamed aside and not begun to take away: the rule looks at it like at any other."""
    out = []
    for path in begun:
        try:
            if not os.path.lexists(named(path)) and why_not(path) is None and changed(path, named(path).name) is None:
                os.rename(path, named(path))
                out.append(str(named(path)))
        except OSError:
            continue
    return out


def finish(begun, installed, update):
    """Takes the rest away of what an earlier run had decided on and begun to remove. Returns what it took away."""
    decided = {p for row in lines(RECEIPTS) if row.get('phase') == 'decided' for p in row.get('going', []) if isinstance(p, str)}
    out = []
    for path in begun:
        was = named(path)
        marks = [(str(path),)] + ([] if os.path.lexists(was) else [words(was.name, path.parent != RELEASES)])
        try:
            st = os.lstat(path)
            if str(was) not in decided or os.path.lexists(f'{was}.keep') or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or holds_mount(path) or who_names(marks) or updating():
                continue
            sweep(path)
        except OSError:
            continue
        out.append(str(path))
        record({'at': now(), 'update': update, 'phase': 'removed', 'path': str(path), 'half': True})
        twin = next((v['path'] for v in installed if v['name'] == was.name), None)
        if twin and path.parent != RELEASES and not os.path.lexists(was):
            leave_note({'path': str(was), 'name': was.name, 'twin': twin})
    return out


def apply(update, limit=True):
    """Runs the rule once."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(STATE / 'old-releases.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    entry = {'at': now(), 'update': update, 'phase': 'done', 'outcome': None, 'removed': [], 'left': []}
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if limit and os.path.realpath(LINK) != SELF:
            entry['outcome'] = 'this is no longer the installed old_releases.py: nothing removed'
            return entry
        name = current()
        reason = updating() or ('the version in use is not known' if name is None else not_running(name))
        if reason:
            entry['outcome'] = f'{reason}: nothing removed'
            return entry
        installed, copies, apart, begun = find()
        if begun:
            entry['back'] = put_back(begun)
            installed, copies, apart, begun = find()
        entry.update(installed=len(installed), copies=len(copies), apart=apart)
        three, going, missing = decide(installed, copies, name)
        entry.update(stay=[v['path'] for v in three], newer=[v['path'] for v in installed + copies if v['verdict'] == 'newer'],
                     kept=[{'path': v['path'], 'why': v['keep']} for v in installed + copies if v['verdict'] == 'kept'])
        if missing:
            entry['outcome'] = f'{missing}: nothing removed'
            return entry
        busy = users(going)     # what cannot go anyway does not count against the limit
        entry['left'] = [{'path': v['path'], 'why': f"in use: {busy[v['path']]}"} for v in going if v['path'] in busy]
        going = [v for v in going if v['path'] not in busy]
        versions, staged, too_many = many(going)
        if limit and too_many:
            entry['outcome'] = f'{versions} installed versions and {staged} staged copies would go, more than {LIMIT} and {COPY_LIMIT} at once: nothing removed; by hand: {COMMAND} prune --authorize "user:…"'
            return entry
        if going or begun:
            for v in three:
                reason = updating()
                wrong = None if reason else changed(v['path'])
                if reason or wrong:
                    entry['outcome'] = (reason or f"{v['path']} is not as released ({wrong})") + ': nothing removed'
                    return entry
        if begun:
            entry['finished'] = finish(begun, installed, update)
        if going:
            record({'at': now(), 'update': update, 'phase': 'decided', 'going': [v['path'] for v in going], 'stay': entry['stay']})
        for v in sorted(going, key=lambda v: v['made_ns']):   # oldest first
            held = size(v['path'])
            why = remove(v, three)
            row = {'path': v['path'], 'why': why} if why else {'path': v['path'], 'size': held, 'made': v['made']}
            entry['left' if why else 'removed'].append(row)
            record({'at': now(), 'update': update, 'phase': 'left' if why else 'removed', **row})
        said = [f"{len(entry['removed'])} removed ({gb(sum(r['size'] for r in entry['removed']))})"] if entry['removed'] or entry['left'] else []
        said.append(', '.join(label(v) for v in three) + ' stay')
        if not said[1:]:
            said.append('nothing to remove')
        if entry['left']:
            said.append(f"{len(entry['left'])} could not be removed (" + ', '.join(f"{short(Path(r['path']).name)}: {r['why']}" for r in entry['left'][:3]) + (', …' if entry['left'][3:] else '') + ')')
        for key, words in (('back', 'renamed before, got their names back'), ('finished', 'half removed before, now gone')):
            if entry.get(key):
                said.append(f'{len(entry[key])} {words}')
        entry['outcome'] = '; '.join(said)
        return entry
    except Exception as error:
        entry['outcome'] = f"stopped by {type(error).__name__}: {' '.join(str(error).split())[:200]}; {len(entry['removed'])} removed before"
        return entry
    finally:
        try:
            record(entry)
        finally:
            os.close(lock)


# ---- beside an update
def ended(update, since):
    """The line this update left in the history, or None while it has not ended. A line from before it began is another one's."""
    for row in reversed(lines(HISTORY)):
        if row.get('id') == update:
            end = moment(row.get('at'))
            return row if end is not None and end >= int(since) - 1 else None
    return None


def why_no_go_live(update, before, installed):
    """Why what is in use now is not a go-live of this update, or None. `installed`: what was in use when it ended."""
    was, name = version_of(before) if before else None, current()
    if name is None or was is None:
        return f"the version {'in use' if name is None else 'before'} is not known"
    if name != installed:     # gone back, or the next go-live: that one's own step looks
        return f'{short(name)} is in use, which this update did not install'
    if any(row.get('phase') == 'done' and row.get('update') == update for row in lines(RECEIPTS)):
        return 'already done for this update'
    reason = not_running(name)
    if reason:
        return reason
    if name in came_before(was) or name == installed_over(was):
        return f'{short(name)} is a step back from {short(was)}'
    # Built on one that was stepped back to before it was installed: the activation itself refuses any other but the one in use.
    if built_on(RELEASES / name) not in [was, *came_before(was)]:
        record({'at': now(), 'update': update, 'phase': 'odd', 'version': name, 'over': was})
        return f'{short(name)} was not built on {short(was)}, the version in use before it, nor on one that goes back to'
    return None


def after(update, since, before, wait=None, poll=None):
    """Waits for the update to end; runs the rule when it was a go-live. The update is over by then and cannot be affected."""
    if not re.fullmatch(r'update-\d{8}T\d{6}', update):
        raise SystemExit('only an update installs a version; a rollback removes none')
    poll = POLL if poll is None else poll
    deadline = time.monotonic() + (WAIT if wait is None else wait)
    outcome = None
    while (row := ended(update, since)) is None:
        if time.monotonic() >= deadline:
            outcome = 'the update did not end in time'
            break
        time.sleep(poll)
    if row is not None and row.get('status') != 'PASS':
        outcome = f"the update ended {row.get('status')}"
    installed = current()     # seen now: what another one installs later is not this one's
    if outcome is None and before and installed == version_of(before) is not None:
        outcome = 'this update installed no other version'
    while outcome is None:
        time.sleep(SETTLE)
        if not (reason := unsettled()):
            break
        while reason and outcome is None:     # the next update, or a restart; what is in use when it is over is looked at then
            if time.monotonic() >= deadline:
                outcome = f'{reason} (still, when the wait was over)'
            else:
                time.sleep(poll)
                reason = unsettled()
    outcome = outcome or why_no_go_live(update, before, installed)
    if outcome:
        entry = {'at': now(), 'update': update, 'phase': 'done', 'outcome': f'{outcome}: nothing removed', 'removed': [], 'left': []}
        record(entry)
        return entry
    return apply(update)


def unsettled():
    """Why it is not the moment to look: an update is running, or the service does not run the version in use."""
    name = current()
    return updating() or (not_running(name) if name else None)


# ---- what there is
def show(brief=False):
    installed, copies, apart, begun = find()
    if not brief:
        three, going, missing = decide(installed, copies)
        for v in installed + copies:
            say(f"{v['verdict']:8s} {v['kind']:9s} {v['made']}  {gb(size(v['path'])):>8s}  {label(v).split(' (')[0]:6.6s} {v['path']}" + (f"  keep: {v['keep']}" if v['keep'] else ''))
        for item in apart:
            say(f"apart    {item['path']}  ({item['why']})")
        for path in begun:
            say(f'begun    {path}  (an earlier run was stopped while it removed this)')
        if missing:
            say(f'nothing would go: {missing}')
        return
    # The version this update may install becomes the one in use; the one in use now, and the one it was built on, become its ways back.
    name = current()
    back = came_after(name) if name else None
    by = {v['name']: v for v in installed}
    said = f"OpenCode versions: {len(installed)} installed, {len(copies)} staged cop{'y' if len(copies) == 1 else 'ies'}, {gb(sum(size(v['path']) for v in installed + copies))}"
    if name not in by or back not in by:
        said += '; what the version in use goes back to is not known: none goes after this update'
    else:
        going = judge(installed, copies, [None, name, back], min(by[name]['made_ns'], by[back]['made_ns']))
        busy = users(going)
        going = [v for v in going if v['path'] not in busy]
        if not going:
            said += '; none goes if this update installs another'
        elif many(going)[2]:
            said += f'; {len(going)} would go at once if this update installs another, more than the limit: none will; by hand: {COMMAND} prune --authorize "user:…"'
        else:
            said += '; if this update passes and installs another, ' + ('this goes' if len(going) == 1 else 'these go') + ': ' + ', '.join((f"the copy in {v['package']} of " if v['package'] else '') + label(v) for v in going)
        if busy:
            said += f'; {len(busy)} in use, stays' if len(busy) == 1 else f'; {len(busy)} in use, stay'
    if apart or begun:
        said += f'; {len(apart)} set aside' + (f', {len(begun)} half removed' if begun else '')
    last = next((row for row in reversed(lines(RECEIPTS)) if row.get('phase') == 'done' and not any(w in str(row.get('outcome')) for w in HARMLESS)), None)
    left = [row for row in (last or {}).get('left') or [] if not str(row.get('why')).startswith('in use: ')]     # (who uses one is said above)
    if last and (left or ': nothing removed' in str(last.get('outcome')) or str(last.get('outcome')).startswith('stopped by')):
        said += '; last time: ' + ' '.join(str(last['outcome']).split())
    say(said + (f' ({COMMAND} list)' if apart or begun else ''))


def main():
    parser = argparse.ArgumentParser(prog='old_releases', description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    listing = sub.add_parser('list')
    listing.add_argument('--brief', action='store_true')
    late = sub.add_parser('after')
    late.add_argument('--id', required=True)
    late.add_argument('--since', required=True, type=float)
    late.add_argument('--before', required=True)
    hand = sub.add_parser('prune')
    hand.add_argument('--authorize', required=True)
    args = parser.parse_args()
    if args.mode == 'list':
        show(args.brief)
    elif args.mode == 'after':
        print(json.dumps(after(args.id, args.since, args.before)))
    else:
        if not args.authorize.startswith('user:') or len(args.authorize) < 6:
            raise SystemExit('prune needs the user\'s words: --authorize "user:…"')
        print(json.dumps(apply(f'by hand, {args.authorize}', limit=False), indent=1))


if __name__ == '__main__':
    main()
