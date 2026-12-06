#!/usr/bin/env python3
"""Keeps only the database copies of the two newest go-lives that passed.

Every Core go-live (`ocsvc update … -- python3 work/<package>/ops/activate_*.py`) writes a whole copy of the session
database to work/<package>/backups/activation-*/opencode.db, about 16 GB, and nothing removed one: 44 were cleared by
hand on 2026-11-20 (413 GiB), 12 more had been made three days later. No rollback reads one back: rollbacks restore
links, the index and the report. And a copy keeps the full text of every session that has been deleted since.

  db_copies.py list [--brief]              what is there, and what the rule would keep and remove; changes nothing
  db_copies.py after --id ID --since T     started by `ocsvc update` beside the update: waits until update ID has ended
  db_copies.py prune --authorize "user:…"  the same rule now, by hand (no limit on how many go)

The rule. A copy belongs to the update in whose time it was made (the runner's history says when each began and ended and
whether it passed). The two newest updates that passed and left a sound copy are the two go-lives that are kept: the first
copy each of them made, which is the state before it changed anything, and whatever has been made since the older of the
two, by updates that failed too. What is older goes. A copy with a file `opencode.db.keep` beside it stays whatever its age
(the file says why).

`after` runs the rule once for its update, and only when that update passed, itself made a copy, and that copy is sound.
Nothing is removed when there are not two such go-lives, when more than LIMIT would go at once, when the live database
cannot be read, or when this file is no longer the installed one. A copy that holds more than twice the sessions or the
messages of the newest one is left for a person: the database may have lost something.

Only a file of exactly this shape is ever removed: work/<package>/backups/activation-*/opencode.db, reached through no
symbolic link, a plain file of the caller's with one name, at one path, not the live database, with what an activation
leaves beside it, with no journal or write-ahead log of its own, not open in any process, and holding sessions. All of it
is looked at again right before the removal. Whole copies elsewhere in a package's backups, tmp, evidence or build (three
levels, 256 MB or more) are only reported. The folder, and everything else in it, stays; a note takes the copy's place.

Sound: the whole file is there (page size x pages), PRAGMA quick_check says ok (read immutable: no lock, no WAL), and it
holds at least half the sessions and half the messages of the live database. The answer is kept in
`opencode.db.checked.json` for as long as the file is the same one. What is decided is on disk in db-copies.jsonl before the
first removal, and every removal before the next.
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get('HOME') or Path.home())
WORK = HOME / 'opencode/work'
LIVE = HOME / '.local/share/opencode/opencode.db'
STATE = HOME / '.local/state/ocsvc'
HISTORY = STATE / 'update-history.jsonl'
RECEIPTS = STATE / 'db-copies.jsonl'
LINK = HOME / '.local/opt/ocsvc-copies/db_copies.py'
KEEP = 2
LIMIT = 4                 # an automatic run that would remove more than this removes nothing
WAIT = 3 * 3600           # how long `after` waits for the update to end
SETTLE = 120              # how long it then lets the restarted service settle before it reads a copy of 16 GB
POLL = 5
NAME = 'opencode.db'
SIGNS = ('manifest.json', 'report.md', 'opencode.jsonc', 'config')   # what an activation keeps beside its copy
OTHER_MIN = 256 << 20     # other copies of at least this size are reported
COMMAND = f'python3 {LINK}'


# ---- small things
def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def gb(n):
    return f'{n / 1e9:.1f} GB'


def say(text):
    print(text.encode('utf-8', 'backslashreplace').decode())


def uri(path, immutable=True):
    quoted = str(path).replace('%', '%25').replace('?', '%3f').replace('#', '%23')
    return f'file:{quoted}?mode=ro' + ('&immutable=1' if immutable else '')


def identity(st):
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def counts(path, immutable=True):
    """(sessions, messages) a database holds, or None when it is not a session database or cannot be read."""
    try:
        db = sqlite3.connect(uri(path, immutable), uri=True, timeout=30)
        try:
            return (db.execute('select count(*) from session_v2').fetchone()[0], db.execute('select count(*) from session_message').fetchone()[0])
        finally:
            db.close()
    except sqlite3.Error:
        return None


def whole(path):
    """The header's page size times its page count is the size of the file."""
    with open(path, 'rb') as stream:
        head = stream.read(100)
    if len(head) < 100 or not head.startswith(b'SQLite format 3\0'):
        return False
    page = struct.unpack('>H', head[16:18])[0]
    return (65536 if page == 1 else page) * struct.unpack('>I', head[28:32])[0] == os.path.getsize(path)


def forget(path):
    """Reading 16 GB would leave them in memory in place of what the machine is working with."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except OSError:
        pass


def open_in(dev, ino):
    """A process that has this file open, as far as this user can see."""
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            for fd in os.listdir(f'/proc/{pid}/fd'):
                try:
                    st = os.stat(f'/proc/{pid}/fd/{fd}')
                except OSError:
                    continue
                if (st.st_dev, st.st_ino) == (dev, ino):
                    return int(pid)
        except OSError:
            continue
    return None


def write_private(path, text):
    """A new file put in the place of what was there, never written through it."""
    temporary = path.with_name(f'.{path.name}.{os.getpid()}')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(text)
    os.replace(temporary, path)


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
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(RECEIPTS, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(entry) + '\n').encode())
        os.fsync(fd)
    finally:
        os.close(fd)


# ---- the updates, from the runner's history
def moment(text):
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def began(name, end):
    """When the update of this id began: its id is the local time. The hour a clock change repeats is the later one before its end."""
    local = datetime.datetime.strptime(name[len('update-'):], '%Y%m%dT%H%M%S')
    starts = [local.replace(fold=fold).timestamp() for fold in (0, 1)]
    return max([start for start in starts if start <= end], default=None)


def updates():
    out = []
    for row in lines(HISTORY):
        name, end = row.get('id'), moment(row.get('at'))
        if isinstance(name, str) and re.fullmatch(r'update-\d{8}T\d{6}', name) and end is not None:
            try:
                start = began(name, end)
            except ValueError:
                continue
            if start is not None:
                out.append({'id': name, 'status': row.get('status'), 'start': start, 'end': end})
    return out


def within(copy, start, end):
    return int(start) - 1 <= copy['identity'][3] / 1e9 <= end + 2


# ---- the copies
def why_not(path, live):
    """Why this file is not a copy the rule may remove, or None."""
    path = Path(path)
    try:
        st = os.lstat(path)
    except OSError as error:
        return f'cannot be looked at ({error.strerror})'
    if stat.S_ISLNK(st.st_mode) or os.path.realpath(path) != str(path):
        return 'reached through a symbolic link'
    if not stat.S_ISREG(st.st_mode):
        return 'not a plain file'
    if live is not None and (st.st_dev, st.st_ino) == live:
        return 'it is the live database'
    if st.st_uid != os.getuid():
        return 'belongs to another user'
    if st.st_nlink != 1:
        return f'has {st.st_nlink} names (hard links)'
    if st.st_mtime > time.time() + 3600:
        return 'its time is in the future'
    if not any((path.parent / sign).exists() for sign in SIGNS):
        return 'not beside what an activation keeps'
    for extra in ('-wal', '-journal'):
        try:
            if os.path.getsize(f'{path}{extra}'):
                return f'has its own {extra[1:]}'
        except OSError:
            pass
    try:
        with open(path, 'rb') as stream:
            if stream.read(16) != b'SQLite format 3\0':
                return 'not a SQLite file'
    except OSError as error:
        return f'cannot be read ({error.strerror})'
    return None


def live_identity():
    try:
        st = os.stat(LIVE)
        return st.st_dev, st.st_ino
    except OSError:
        return None


def packages(apart=None):
    try:
        names = sorted(os.listdir(WORK))
    except OSError:
        return
    for name in names:
        package = WORK / name
        try:
            if not stat.S_ISLNK(os.lstat(package).st_mode) and package.is_dir():
                os.listdir(package)
                yield package
        except OSError as error:
            if apart is not None:
                apart.append({'path': str(package), 'why': f'cannot be looked into ({error.strerror})'})


def find():
    """(copies of the rule's shape, newest first; what is of that shape but not for the rule)"""
    live, copies, apart, passed = live_identity(), [], [], [u for u in updates() if u['status'] == 'PASS']
    for package in packages(apart):
        backups = package / 'backups'
        try:
            if backups.is_symlink() or not backups.is_dir():
                continue
            folders = sorted(name for name in os.listdir(backups) if name.startswith('activation-'))
        except OSError as error:
            apart.append({'path': str(backups), 'why': f'cannot be looked into ({error.strerror})'})
            continue
        for name in folders:
            path = backups / name / NAME
            if not os.path.lexists(path):
                if (backups / name).is_dir() and not os.access(backups / name, os.X_OK):
                    apart.append({'path': str(path), 'why': 'its folder cannot be looked into'})
                continue
            reason = why_not(path, live)
            if reason:
                try:
                    made = os.lstat(path).st_mtime
                except OSError:
                    made = None
                apart.append({'path': str(path), 'why': reason, 'made': made})
                continue
            try:
                st = os.lstat(path)
            except OSError:
                continue
            held, note = path.with_name(NAME + '.keep'), None
            if os.path.lexists(held):
                try:
                    note = held.read_text(errors='replace').strip()[:200] or 'kept'
                except OSError:
                    note = 'kept'
            copy = {'path': str(path), 'made': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)), 'size': st.st_size, 'identity': identity(st), 'keep': note}
            copy['update'] = next((u['id'] for u in reversed(passed) if within(copy, u['start'], u['end'])), None)
            copies.append(copy)
    seen = {}
    for copy in copies:
        seen.setdefault(tuple(copy['identity'][:2]), []).append(copy)
    for same in seen.values():
        if len(same) > 1:
            apart += [{'path': c['path'], 'why': 'the same file at more than one path', 'made': c['identity'][3] / 1e9} for c in same]
            copies = [c for c in copies if c not in same]
    copies.sort(key=lambda c: (c['identity'][3], c['path']), reverse=True)
    return copies, apart


def others(known):
    """Whole copies elsewhere in the packages, which the rule does not reach: reported, never removed."""
    out = []
    for package in packages():
        for top in ('backups', 'tmp', 'evidence', 'build'):
            stack = [(package / top, 0)]
            while stack:
                folder, depth = stack.pop()
                try:
                    entries = list(os.scandir(folder))
                except OSError:
                    continue
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < 2:
                                stack.append((entry.path, depth + 1))
                        elif entry.is_file(follow_symlinks=False) and entry.path not in known and entry.stat(follow_symlinks=False).st_size >= OTHER_MIN:
                            with open(entry.path, 'rb') as stream:
                                if stream.read(16) == b'SQLite format 3\0' and (counts(entry.path) or (0,))[0]:
                                    out.append({'path': entry.path, 'size': entry.stat(follow_symlinks=False).st_size})
                    except OSError:
                        continue
    return out


def checked(copy):
    """What a full check of exactly this file found, or {}."""
    try:
        seen = json.loads(Path(copy['path'] + '.checked.json').read_text())
        return seen if isinstance(seen, dict) and seen.get('identity') == copy['identity'] and seen.get('quick_check') == 'ok' else {}
    except (OSError, ValueError):
        return {}


def sound(copy, live):
    """None when the copy is sound, else what is wrong with it."""
    path, seen = copy['path'], checked(copy)
    if not seen:
        try:
            if not whole(path):
                return 'the file is not whole'
            db = sqlite3.connect(uri(path), uri=True, timeout=30)
            try:
                answer = db.execute('pragma quick_check(1)').fetchone()[0]
            finally:
                db.close()
                forget(path)
        except (sqlite3.Error, OSError) as error:
            return f'{type(error).__name__}: {error}'[:120]
        if answer != 'ok':
            return f'quick_check: {answer}'[:160]
        held = counts(path)
        try:
            if identity(os.lstat(path)) != copy['identity']:
                return 'it changed while it was looked at'
        except OSError:
            return 'it went away while it was looked at'
        if held is None:
            return 'it holds no sessions'
        seen = {'identity': copy['identity'], 'quick_check': 'ok', 'sessions': held[0], 'messages': held[1], 'at': now()}
        try:
            write_private(Path(path + '.checked.json'), json.dumps(seen) + '\n')
        except OSError:
            pass
    copy['sessions'], copy['messages'] = seen.get('sessions') or 0, seen.get('messages') or 0
    for what, have, want in (('sessions', copy['sessions'], live[0]), ('messages', copy['messages'], live[1])):
        if have < max(1, (want + 1) // 2) and (what == 'sessions' or want):
            return f'it holds {have} {what}; the live database holds {want}'
    return None


def decide(copies, live=None):
    """Sets `verdict` on each copy: go-live (one of the two that are kept), since, kept, goes, unsound. Returns the go-lives' copies, newest
    first, and what goes. With `live` (its counts) the copies that count are checked; without, they are taken as sound."""
    places = []
    for copy in copies:
        copy['verdict'] = None
    for update in dict.fromkeys(c['update'] for c in copies if c['update']):   # newest first
        if len(places) == KEEP:
            break
        for copy in reversed([c for c in copies if c['update'] == update]):    # its first copy is the state before it changed anything
            wrong = sound(copy, live) if live else None
            if wrong:
                copy.update(verdict='unsound', why=wrong)
                continue
            copy['verdict'] = 'go-live'
            places.append(copy)
            break
    cutoff = places[-1]['identity'][3] if len(places) == KEEP else 0
    for copy in copies:
        if copy['verdict'] is None or (copy['verdict'] == 'unsound' and copy['identity'][3] < cutoff):
            copy['verdict'] = 'since' if copy['identity'][3] >= cutoff else 'kept' if copy['keep'] else copy['verdict'] or 'goes'
    return places, [c for c in copies if c['verdict'] == 'goes']


def remove(copy, stay, update):
    """Removes one copy, after looking at it and at what stays once more. Returns why not, or None."""
    path = Path(copy['path'])
    reason = why_not(path, live_identity())
    if reason:
        return reason
    if os.path.lexists(path.with_name(NAME + '.keep')):
        return 'kept by its .keep file'
    held = counts(path)
    if not held or not held[0]:
        return 'it holds no sessions'
    if any(had > 2 * have for had, have in zip(held, (stay[0]['sessions'], stay[0]['messages']))):
        return f"it holds {held[0]} sessions and {held[1]} messages, more than twice the newest copy's {stay[0]['sessions']} and {stay[0]['messages']}: a person should look"
    for other in stay:
        try:
            if identity(os.lstat(other['path'])) != other['identity']:
                return f"{other['path']} is no longer what was checked"
        except OSError:
            return f"{other['path']} is not there any more"
    try:
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        return f'{type(error).__name__}: {error.strerror}'
    try:
        st = os.stat(NAME, dir_fd=folder, follow_symlinks=False)
        if identity(st) != copy['identity']:
            return 'it changed since it was looked at'
        pid = open_in(st.st_dev, st.st_ino)
        if pid is not None:
            return f'open in process {pid}'
        os.unlink(NAME, dir_fd=folder)
    except OSError as error:
        return f'{type(error).__name__}: {error.strerror}'
    finally:
        os.close(folder)
    try:
        write_private(path.with_name(NAME + '.removed.json'), json.dumps(
            {'removed': now(), 'made': copy['made'], 'size': copy['size'], 'sessions': held[0], 'update': update,
             'rule': f'only the copies of the {KEEP} newest go-lives that passed stay', 'stay': [c['path'] for c in stay]}, indent=1) + '\n')
        Path(copy['path'] + '.checked.json').unlink(missing_ok=True)
    except OSError:
        pass
    return None


def apply(update, window=None, limit=None):
    """Runs the rule once. `window`: something goes only when a copy made in it is there and sound."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(STATE / 'db-copies.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    entry = {'at': now(), 'update': update, 'phase': 'done', 'outcome': None, 'removed': [], 'left': []}
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if window and any(row.get('phase') == 'done' and row.get('update') == update for row in lines(RECEIPTS)):
            entry.update(phase='again', outcome='already done for this update: nothing removed')
            return entry
        if window and os.path.realpath(LINK) != os.path.realpath(__file__):
            entry['outcome'] = 'this is no longer the installed db_copies.py: nothing removed'
            return entry
        copies, apart = find()
        entry.update(copies=len(copies), bytes=sum(c['size'] for c in copies), apart=apart)
        own = [c for c in copies if within(c, *window)] if window else []
        if window and not own:
            aside = next((a for a in apart if a.get('made') and int(window[0]) - 1 <= a['made'] <= window[1] + 2), None)
            entry['outcome'] = (f"its copy {aside['path']} is set aside ({aside['why']})" if aside else 'this update made no copy of its own') + ': nothing removed'
            return entry
        live = counts(LIVE, immutable=False)
        if not live:
            entry['outcome'] = 'the live database cannot be read: nothing removed'
            return entry
        places, going = decide(copies, live)
        entry.update(golives=[c['path'] for c in places], kept=[{'path': c['path'], 'why': c['keep']} for c in copies if c['verdict'] == 'kept'],
                     unsound=[{'path': c['path'], 'why': c['why']} for c in copies if c['verdict'] == 'unsound'])
        bad = next((c for c in own if c['verdict'] == 'unsound'), None)
        if bad and not any(c['verdict'] == 'go-live' for c in own):
            entry['outcome'] = f"the copy this update made is not sound ({bad['why']}): nothing removed"
        elif len(places) < KEEP:
            entry['outcome'] = f'{len(places)} go-live{"" if len(places) == 1 else "s"} that passed with a sound copy, {KEEP} are needed: nothing removed'
        elif limit is not None and len(going) > limit:
            entry['outcome'] = f'{len(going)} would go, more than {limit} at once: nothing removed; by hand: {COMMAND} prune --authorize "user:…"'
        else:
            if going:
                record({'at': now(), 'update': update, 'phase': 'decided', 'going': [c['path'] for c in going], 'stay': entry['golives']})
            for copy in reversed(going):   # oldest first
                reason = remove(copy, places, update)
                row = {'path': copy['path'], 'why': reason} if reason else {'path': copy['path'], 'size': copy['size'], 'made': copy['made']}
                entry['left' if reason else 'removed'].append(row)
                record({'at': now(), 'update': update, 'phase': 'left' if reason else 'removed', **row})
            entry['outcome'] = (f"{len(entry['removed'])} removed ({gb(sum(c['size'] for c in entry['removed']))}), the copies of {len(places)} go-lives stay"
                                + (f", {len(entry['left'])} could not be removed" if entry['left'] else ''))
        entry['others'] = others({c['path'] for c in copies} | {a['path'] for a in apart})
        return entry
    except Exception as error:
        entry['outcome'] = f"stopped by {type(error).__name__}: {error}; {len(entry['removed'])} removed before"
        return entry
    finally:
        try:
            if entry['phase'] == 'done':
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


def after(update, since, wait=None, poll=None):
    """Waits for the update to end; runs the rule when it passed. The update is over by then and cannot be affected."""
    if not re.fullmatch(r'update-\d{8}T\d{6}', update):
        raise SystemExit('only an update has copies to keep; a rollback removes none')
    deadline = time.monotonic() + (WAIT if wait is None else wait)
    outcome = None
    while (row := ended(update, since)) is None:
        if time.monotonic() >= deadline:
            outcome = 'the update did not end in time: nothing removed'
            break
        time.sleep(POLL if poll is None else poll)
    if row is not None and row.get('status') != 'PASS':
        outcome = f"the update ended {row.get('status')}: nothing removed"
    if outcome:
        entry = {'at': now(), 'update': update, 'phase': 'done', 'outcome': outcome, 'removed': [], 'left': []}
        record(entry)
        return entry
    time.sleep(SETTLE)
    return apply(update, window=(since, moment(row['at'])), limit=LIMIT)


# ---- what there is
def short(path):
    return '/'.join(Path(path).parts[-4:-1])


def show(brief=False):
    copies, apart = find()
    places, going = decide(copies)
    if not brief:
        for copy in copies:
            seen = checked(copy)
            say(f"{copy['verdict']:7s} {copy['made']}  {gb(copy['size']):>8s}  {copy['path']}" + (f"  checked, {seen['sessions']} sessions" if seen else '  not checked')
                + ('' if copy['update'] else '  (no update that passed made it)') + (f"  keep: {copy['keep']}" if copy['keep'] else ''))
        for item in apart:
            say(f"apart   {item['path']}  ({item['why']})")
        for item in others({c['path'] for c in copies} | {a['path'] for a in apart}):
            say(f"other   {gb(item['size']):>8s}  {item['path']}  (not of the rule's shape: never removed by it)")
        return
    # The copy this update may make takes one of the places.
    newest = places[:KEEP - 1]
    cutoff = newest[-1]['identity'][3] if len(newest) == KEEP - 1 and newest else None
    going = [c for c in copies if cutoff is not None and c['identity'][3] < cutoff and not c['keep']]
    said = f"database copies: {len(copies)} of go-lives, {gb(sum(c['size'] for c in copies))}"
    if not going:
        said += '; none goes if this update makes another'
    elif len(going) > LIMIT:
        said += f'; {len(going)} would go at once if this update makes another, more than {LIMIT}: none will'
    else:
        said += f"; if this update passes and makes another, {'this goes' if len(going) == 1 else 'these go'}: " + ', '.join(short(c['path']) for c in going)
    if apart:
        said += f'; {len(apart)} set aside'
    last = next((row for row in reversed(lines(RECEIPTS)) if row.get('phase') == 'done'), None)
    if last and not last.get('removed') and 'made no copy' not in str(last.get('outcome')) and ': nothing removed' in str(last.get('outcome')):
        said += f"; last time: {last['outcome']}"
    elif last and last.get('left'):
        said += f"; last time {len(last['left'])} could not be removed"
    say(said + (f' ({COMMAND} list)' if apart or len(going) > LIMIT else ''))


def main():
    parser = argparse.ArgumentParser(prog='db_copies', description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    listing = sub.add_parser('list')
    listing.add_argument('--brief', action='store_true')
    late = sub.add_parser('after')
    late.add_argument('--id', required=True)
    late.add_argument('--since', required=True, type=float)
    hand = sub.add_parser('prune')
    hand.add_argument('--authorize', required=True)
    args = parser.parse_args()
    if args.mode == 'list':
        show(args.brief)
    elif args.mode == 'after':
        print(json.dumps(after(args.id, args.since)))
    else:
        if not args.authorize.startswith('user:'):
            raise SystemExit('prune needs the user\'s words: --authorize "user:…"')
        print(json.dumps(apply(f'by hand, {args.authorize}'), indent=1))


if __name__ == '__main__':
    main()
