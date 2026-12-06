#!/usr/bin/env python3
"""Starts the two steps beside an OpenCode update when whoever started the update did not.

`ocsvc update --authorize …` starts, beside the update runner, a step that looks after the database copies (db_copies.py) and one that
looks after the installed versions (old_releases.py). An update started another way (another copy of the wrapper, the runner called
directly, a caller that cannot see those files) had neither: on 2026-11-26 the go-live of 5.90 left 5.87 and two staged copies behind.

A systemd path unit (ocsvc-beside.path) starts this when a runner's unit appears, and when a runner writes its history. While a runner
is there it looks at the runner's status every POLL seconds, then once more at the end, and does nothing the wrapper does already:

- An authorized update (id update-YYYYmmddTHHMMSS) whose runner is alive and drains, before it has run anything: the version in use is
  read at once (it is what the update may install a version over), then the wrapper has GRACE seconds to start the steps itself. A step
  it has not started by then is started here, exactly as the wrapper starts it.
- One first seen when it runs already, or only by its line in the history (it ended while nothing looked, or this was stopped before it
  had written what it did): the steps are started all the same, but the version step is told that the version before is not known, so it
  removes nothing. Updates that ended before this was installed, or more than LATE seconds ago, are left alone.
- A rollback, an update nobody authorized, an id of another shape: nothing, as with the wrapper.

What it saw and started is in ~/.local/state/ocsvc/beside.jsonl, one line for each update, written once its steps are started. It never
touches the update, the runner or the versions themselves. However it ends, its unit waits until no runner is there (the path unit would
start it again at once otherwise).

  beside.py              look (what the path unit runs): while a runner is there, then once more
  beside.py --since T    when it was installed: what ended before T is not looked after
"""
import datetime
import fcntl
import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get('HOME') or Path.home())
STATE = HOME / '.local/state/ocsvc'
STATUS = STATE / 'update-status.json'
HISTORY = STATE / 'update-history.jsonl'
RECORD = STATE / 'beside.jsonl'
CURRENT = HOME / '.local/share/opencode-runtime/current'
COPIES = HOME / '.local/opt/ocsvc-copies/db_copies.py'
VERSIONS = HOME / '.local/opt/ocsvc-releases/old_releases.py'
RECEIPTS = {'copies': STATE / 'db-copies.jsonl', 'versions': STATE / 'old-releases.jsonl'}
UNITS = {'copies': 'ocsvc-copies-{id}', 'versions': 'ocsvc-releases-{id}'}
ID = re.compile(r'update-(\d{8}T\d{6})')
RUNNERS = 'systemd/transient/ocsvc-update-*.service'      # in the runtime folder: the unit of a runner while it is there
DRAINING = ('WAITING_IDLE', 'SETTLING')     # what the runner says before it has run anything
GRACE = 10          # seconds the wrapper has to start the steps itself
POLL = 0.5
LATE = 3 * 3600     # an update that ended longer ago than this is not looked after any more
TAIL = 1 << 20      # how much of the end of the history is read


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def lines(path, tail=None):
    """The JSON objects of a file of lines (of its last `tail` bytes)."""
    try:
        with open(path, 'rb') as stream:
            if tail:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - tail))
            text = stream.read().decode(errors='replace')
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
    fd = os.open(RECORD, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        end = os.fstat(fd).st_size
        data = (b'\n' if end and os.pread(fd, 1, end - 1) != b'\n' else b'') + (json.dumps(entry, ensure_ascii=False) + '\n').encode()
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    finally:
        os.close(fd)


def began(update):
    """When the update was asked for, as its id says (local time, as the wrapper writes it); of the two readings of the hour a clock change
    repeats, the earlier. None for an id that is no time."""
    found = ID.fullmatch(update) if isinstance(update, str) else None
    try:
        local = datetime.datetime.strptime(found[1], '%Y%m%dT%H%M%S') if found else None
    except ValueError:
        return None
    return int(min(local.replace(fold=fold).timestamp() for fold in (0, 1))) if local else None


def moment(text):
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def asked(update, row):
    """Whether this is an update the wrapper would start the steps for: an id that is a time, and somebody's words."""
    return began(update) is not None and bool(row.get('authorization'))


def alive(status):
    """Whether the runner that wrote this status is running still (a status a runner that died has left behind is no update)."""
    pid = status.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as stream:
            words = stream.read().split(b'\0')
    except OSError:
        return False
    return any(word.endswith(b'update.py') for word in words) and str(status.get('id')).encode() in words


def systemctl(*args):
    try:
        run = subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return run.stdout if run.returncode == 0 else None


def started(step, update):
    """'yes' when this step was started for this update already (its unit is there, or it has written its outcome), 'no', or 'unknown'."""
    if any(row.get('update') == update and row.get('phase') in ('done', 'again') for row in lines(RECEIPTS[step])):
        return 'yes'
    said = systemctl('list-units', '--all', '--plain', '--no-legend', f"{UNITS[step].format(id=update)}.service")
    return 'unknown' if said is None else 'yes' if said.strip() else 'no'


def command(step, update, since, before):
    """The step as ~/.local/bin/ocsvc starts it."""
    unit = f'--unit={UNITS[step].format(id=update)}'
    if step == 'copies':
        return ['systemd-run', '--user', '--quiet', '--collect', unit, '-p', 'RuntimeMaxSec=14400', '-p', 'Nice=15', '-p', 'IOSchedulingClass=idle',
                '/usr/bin/python3', '-I', '-B', str(COPIES), 'after', '--id', update, '--since', str(since)]
    return ['systemd-run', '--user', '--quiet', '--collect', unit, '-p', 'RuntimeMaxSec=28800', '-p', 'Nice=15', '-p', 'IOSchedulingClass=idle',
            '/usr/bin/python3', '-I', '-B', str(VERSIONS), 'after', '--id', update, '--since', str(since), '--before', before]


def start(update, since, before, grace):
    """Starts what the wrapper has not started within `grace` seconds. Returns step -> what happened."""
    deadline, out = time.monotonic() + grace, {}
    while True:
        for step in UNITS:
            if step not in out:
                said = started(step, update)
                if said == 'yes':
                    out[step] = 'started by its caller'
                elif said == 'unknown' and time.monotonic() >= deadline:
                    out[step] = 'not started: whether it was started already cannot be asked'
        if len(out) == len(UNITS) or time.monotonic() >= deadline:
            break
        time.sleep(POLL)
    for step in UNITS:
        if step in out:
            continue
        tool = COPIES if step == 'copies' else VERSIONS
        if not os.access(tool, os.R_OK):
            out[step] = f'not started: {tool} is missing'
            continue
        try:
            run = subprocess.run(command(step, update, since, before), capture_output=True, text=True, timeout=60)
            out[step] = 'started here' if run.returncode == 0 else f"not started: systemd-run said {' '.join((run.stderr or run.stdout).split())[:200] or run.returncode}"
        except (OSError, subprocess.SubprocessError) as error:
            out[step] = f'not started: {type(error).__name__}: {error}'[:200]
    return out


def look(installed, note):
    """One look at the status and the history. `note` takes what went wrong with one of them; the others are looked at all the same."""
    seen = {row.get('update') for row in lines(RECORD) if row.get('phase') == 'seen'}
    try:
        status = json.loads(STATUS.read_text())
        status = status if isinstance(status, dict) else {}
    except (OSError, ValueError):
        status = {}
    update = status.get('id')
    try:
        if asked(update, status) and update not in seen and status.get('status') in (*DRAINING, 'RUNNING') and alive(status):
            # Read first: what is in use while the update drains is what it may install a version over. Once it runs, that may be gone.
            before = os.path.realpath(CURRENT) if status['status'] in DRAINING and os.path.lexists(CURRENT) else ''
            since = min(int(time.time()), began(update))
            steps = start(update, since, before, GRACE)
            record({'at': now(), 'phase': 'seen', 'update': update, 'status': status['status'], 'before': before, 'since': since, 'steps': steps})
            seen.add(update)
    except Exception as error:
        note(error)
    cut = max(installed, time.time() - LATE)
    for row in lines(HISTORY, TAIL):
        try:
            update, end = row.get('id'), moment(row.get('at'))
            if not asked(update, row) or update in seen or end is None or end < cut:
                continue
            since = min(int(end), began(update))
            # It has ended: what the wrapper had started is there or has said so; a step that is neither was never started.
            steps = start(update, since, '', 0)
            record({'at': now(), 'phase': 'seen', 'update': update, 'status': row.get('status'), 'before': '', 'since': since, 'steps': steps, 'late': True})
            seen.add(update)
        except Exception as error:
            note(error)


def signature(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def runner_there():
    return bool(glob.glob(os.path.join(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}', RUNNERS)))


def main():
    if sys.argv[1:2] == ['--since']:
        record({'at': now(), 'phase': 'installed', 'since': float(sys.argv[2])})
        return
    said = set()

    def note(error):
        """What went wrong, once a run for each kind of it: not a line for every look."""
        text = f'{type(error).__name__}: {error}'[:300]
        if text not in said:
            said.add(text)
            try:
                record({'at': now(), 'phase': 'error', 'error': text})
            except OSError:
                pass

    lock = None
    try:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(STATE / 'beside.lock', os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError as error:
        note(error)
    # The runner writes its first status a moment after its unit appears, and the path unit starts this again at once if it ends while
    # a runner is there: so it stays as long as a runner is there, whatever it finds, and looks whenever the status or the history changed.
    last = None
    while True:
        there = runner_there()
        mark = [signature(path) for path in (STATUS, HISTORY)]
        if mark != last:
            last = mark
            try:
                installed = max((row['since'] for row in lines(RECORD) if row.get('phase') == 'installed' and isinstance(row.get('since'), (int, float))), default=None)
                if installed is not None:     # (not installed: what ended at any time before is not this one's to look after)
                    look(installed, note)
            except Exception as error:
                note(error)
        if not there:
            break
        time.sleep(POLL)
    if lock is not None:
        os.close(lock)


if __name__ == '__main__':
    # as the runner: a unit of the user's manager may lack these, and systemd-run needs the bus
    os.environ.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    os.environ.setdefault('DBUS_SESSION_BUS_ADDRESS', f"unix:path={os.environ['XDG_RUNTIME_DIR']}/bus")
    main()
