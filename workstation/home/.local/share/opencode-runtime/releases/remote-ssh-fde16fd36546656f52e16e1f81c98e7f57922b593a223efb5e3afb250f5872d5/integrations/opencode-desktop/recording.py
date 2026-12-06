"""Bounded successful-input annotations for an explicitly registered recorder.

No capture, input, subprocess, shell, inference, or implicit recorder discovery.
The CLI calls register_started after its own successful recorder start. Controllers
call append_success once after a successful dispatch, before later observation.
The v1 event file remains compatible with the extracted MIT upstream recorder.
"""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import time

MAX_STATE = 32768
MAX_LOG = 2 * 1024 * 1024
MAX_EVENTS = 10000
MAX_AGE_MS = 24 * 60 * 60 * 1000


class RecordingError(ValueError):
    pass


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _json(data):
    def pairs(rows):
        out = {}
        for key, value in rows:
            if key in out:
                raise RecordingError('Duplicate JSON key')
            out[key] = value
        return out
    return json.loads(data, object_pairs_hook=pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(RecordingError('Nonfinite JSON')))


def _absolute(path):
    value = os.path.abspath(os.fspath(path))
    if '\0' in value or len(value) > 4096:
        raise RecordingError('Invalid path')
    return value


def _identity(st):
    return [st.st_dev, st.st_ino]


@contextmanager
def _parent(path):
    """Walk directories without symlink traversal, retaining the final dirfd."""
    path = _absolute(path)
    parts = Path(path).parts
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in parts[1:-1]:
            other = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=fd)
            os.close(fd)
            fd = other
            s = os.fstat(fd)
            if s.st_uid not in (0, os.getuid()):
                raise RecordingError('Untrusted parent owner')
            # Sticky /tmp is permitted; each child still has its own owner check.
            if s.st_mode & 0o022 and not (s.st_uid == 0 and s.st_mode & stat.S_ISVTX):
                raise RecordingError('Writable parent directory')
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _check_file(st, maximum=None):
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
        raise RecordingError('File must be a singly linked owned regular file')
    if st.st_mode & 0o022 or (maximum is not None and st.st_size > maximum):
        raise RecordingError('Writable or oversized file')


def _read(path, maximum):
    with _parent(path) as (directory, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=directory)
        try:
            before = os.fstat(fd)
            _check_file(before, maximum)
            data = bytearray()
            while len(data) <= maximum:
                chunk = os.read(fd, min(65536, maximum + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            after = os.fstat(fd)
            if len(data) > maximum or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise RecordingError('File changed or exceeded bound')
            value = _json(data)
            if not isinstance(value, dict):
                raise RecordingError('JSON object required')
            return value, _identity(after)
        finally:
            os.close(fd)


def _atomic(path, value, expected=None, maximum=MAX_STATE):
    raw = (json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode()
    if len(raw) > maximum:
        raise RecordingError('Serialized file exceeds bound')
    with _parent(path) as (directory, name):
        temp = '.recording-' + secrets.token_hex(12)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        try:
            view = memoryview(raw)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
            if expected is not None:
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                _check_file(current, maximum)
                if _identity(current) != expected:
                    raise RecordingError('File identity changed')
            new_identity = _identity(os.fstat(fd))
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            return new_identity
        finally:
            os.close(fd)
            try:
                os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass


def _process_identity(pid):
    if not _integer(pid, 1, 2**31 - 1):
        raise RecordingError('Invalid PID')
    base = Path('/proc') / str(pid)
    # Every proc read is bounded; /proc is kernel-owned, not caller supplied.
    def read(name, limit):
        with (base / name).open('rb') as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise RecordingError('Process metadata too large')
        return data
    def start_ticks():
        raw = read('stat', 8192)
        fields = raw[raw.rfind(b')') + 2:].split()
        if fields[0] in (b'Z', b'X'):
            raise RecordingError('Recorder is no longer live')
        return int(fields[19])
    started = start_ticks()
    uids = next(line.split()[1:] for line in read('status', 16384).splitlines() if line.startswith(b'Uid:'))
    if [int(value) for value in uids] != [os.getuid()] * 4:
        raise RecordingError('Process UID mismatch')
    exe = os.readlink(base / 'exe')
    executable = os.stat(base / 'exe')
    args = [os.fsdecode(value) for value in read('cmdline', 65536).rstrip(b'\0').split(b'\0')]
    cwd = os.readlink(base / 'cwd')
    with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as source:
        boot_id = source.read(64).strip()
    if start_ticks() != started:
        raise RecordingError('PID changed during inspection')
    return {'pid': pid, 'start_ticks': started, 'uid': os.getuid(), 'boot_id': boot_id,
            'exe': exe, 'exe_identity': _identity(executable), 'args': args, 'cwd': cwd}


def event_from_success(action, args, outcome, *, point=None, to_point=None):
    """Pure translation of trusted execution receipts, never proposed actions."""
    if not isinstance(outcome, dict) or outcome.get('status') not in ('performed', 'verified'):
        return None
    if not isinstance(args, dict):
        return None
    if action in ('type_keys', 'set_text', 'insert_text'):
        text = args.get('text')
        if not isinstance(text, str) or not text or len(text) > 4096 or '\0' in text:
            return None
        if action == 'type_keys' and outcome.get('characters_dispatched') != len(text):
            return None
        if action != 'type_keys' and outcome.get('status') != 'verified':
            return None
        return {'type': 'type', 'text': text}
    if action == 'key':
        key = args.get('key')
        return {'type': 'key', 'key': key} if isinstance(key, str) and 0 < len(key) <= 128 and '\0' not in key else None
    if action not in ('click', 'drag', 'scroll'):
        return None
    def valid_point(p):
        return isinstance(p, (tuple, list)) and len(p) == 2 and all(_integer(n, 0, 131071) for n in p)
    if not valid_point(point):
        return None
    event = {'type': action, 'x': point[0], 'y': point[1]}
    if action == 'scroll':
        amount, direction = args.get('amount', 1), args.get('direction', 'down')
        if not _integer(amount, 1, 10) or direction not in ('up', 'down', 'left', 'right'):
            return None
        event.update(amount=amount, direction=direction)
        expected = amount
    else:
        button = args.get('mouse_button', 'left')
        if button not in ('left', 'middle', 'right'):
            return None
        event['button'] = button
        expected = 1
        if action == 'click':
            expected = args.get('click_count', 1)
            if not _integer(expected, 1, 3):
                return None
            event['count'] = expected
        elif not valid_point(to_point):
            return None
        else:
            event.update(to_x=to_point[0], to_y=to_point[1])
    if outcome.get('actions_sent') != expected:
        return None
    return event


class RecordingBridge:
    """One explicitly owned active recorder per user; ambiguous starts refused."""
    def __init__(self, directory=None):
        base = os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
        self.directory = _absolute(directory or Path(base) / 'opencode-desktop-recording')
        self.active = str(Path(self.directory) / 'active.json')

    @contextmanager
    def _lock(self, create=False):
        with _parent(str(Path(self.directory) / 'lock')) as (directory, name):
            metadata = os.fstat(directory)
            if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                raise RecordingError('Registry directory must be private and owned')
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            fd = os.open(name, flags | (os.O_CREAT if create else 0), 0o600, dir_fd=directory)
            try:
                _check_file(os.fstat(fd), 0)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
            finally:
                os.close(fd)

    def _validate(self, owned):
        process = _process_identity(owned['process']['pid'])
        if process != owned['process']:
            raise RecordingError('Recorder process identity changed')
        state, pid_identity = _read(owned['pidfile'], MAX_STATE)
        if pid_identity != owned['pidfile_identity'] or state != owned['state']:
            raise RecordingError('Recorder pidfile changed')
        log, event_identity = _read(owned['events'], MAX_LOG)
        if event_identity != owned['events_identity']:
            raise RecordingError('Recording sidecar identity changed')
        if any(log.get(key) != owned['log_header'].get(key) for key in ('version', 'started_at_ms', 'width', 'height', 'fps')):
            raise RecordingError('Recording sidecar header changed')
        with _parent(owned['output']) as (directory, name):
            output = os.stat(name, dir_fd=directory, follow_symlinks=False)
            _check_file(output)
            if _identity(output) != owned['output_identity']:
                raise RecordingError('Recording output changed')
        if not isinstance(log.get('events'), list) or len(log['events']) >= MAX_EVENTS:
            raise RecordingError('Invalid or full event log')
        return log

    def register_started(self, pidfile, *, not_before_ns, display, ffmpeg='/usr/bin/ffmpeg'):
        """Trusted CLI only, immediately after successful record start.

        not_before_ns is taken by the CLI BEFORE spawning its recorder command.
        No input argument/tool schema exposes this registration API.
        """
        if not _integer(not_before_ns, 1, time.time_ns()) or time.time_ns() - not_before_ns > 15_000_000_000:
            raise RecordingError('Registration must follow an explicit fresh start')
        pidfile = _absolute(pidfile)
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        with self._lock(create=True):
            try:
                current, _ = _read(self.active, MAX_STATE)
                self._validate(current)
            except (OSError, ValueError, KeyError, TypeError, StopIteration, RecursionError):
                pass
            else:
                raise RecordingError('Another owned recording is active')
            state, pid_identity = _read(pidfile, MAX_STATE)
            process = _process_identity(state['pid'])
            expected_exe = os.path.realpath(ffmpeg)
            if process['exe'] != expected_exe or process['exe_identity'] != _identity(os.stat(expected_exe)):
                raise RecordingError('Recorder executable mismatch')
            args = process['args']
            if args.count('-i') != 1 or not any(args[i:i+2] == ['-f', 'x11grab'] for i in range(len(args)-1)):
                raise RecordingError('Not a single-display X11 recorder')
            if not isinstance(display, str) or not display or state['display'] != display or args[args.index('-i') + 1] != display:
                raise RecordingError('Capture display mismatch')
            output = _absolute(Path(process['cwd']) / state['output'])
            if _absolute(Path(process['cwd']) / args[-1]) != output:
                raise RecordingError('Capture output mismatch')
            events = str(Path(output).with_suffix('.events.json')) if Path(output).suffix else output + '.events.json'
            if _absolute(Path(process['cwd']) / state['events_path']) != events:
                raise RecordingError('Unexpected recording sidecar path')
            log, event_identity = _read(events, MAX_LOG)
            started = log.get('started_at_ms')
            if not _integer(started, not_before_ns // 1_000_000, time.time_ns() // 1_000_000):
                raise RecordingError('Sidecar predates this start transaction')
            recorded_second = int(datetime.fromisoformat(state['started_at'].replace('Z', '+00:00')).timestamp())
            if started // 1000 != recorded_second or log.get('version') != 1 or log.get('events') != []:
                raise RecordingError('Fresh compatible empty event log required')
            if not all(_integer(log.get(key), 1, high) for key, high in (('width', 131072), ('height', 131072), ('fps', 240))):
                raise RecordingError('Recording geometry/FPS unavailable')
            # Kernel start time must agree with the fresh sidecar; PID reuse or
            # adopting an older same-argument ffmpeg is not a registration.
            with open('/proc/stat', encoding='ascii') as source:
                boot = next(int(line.split()[1]) for line in source if line.startswith('btime '))
            started_process_ms = (boot + process['start_ticks'] / os.sysconf('SC_CLK_TCK')) * 1000
            if abs(started_process_ms - started) > 2000:
                raise RecordingError('Process and recording start times disagree')
            with _parent(output) as (directory, name):
                output_stat = os.stat(name, dir_fd=directory, follow_symlinks=False)
                _check_file(output_stat)
            owned = {'version': 1, 'process': process, 'pidfile': pidfile,
                     'pidfile_identity': pid_identity, 'state': state, 'display': display,
                     'events': events, 'events_identity': event_identity, 'output': output,
                     'output_identity': _identity(output_stat),
                     'log_header': {key: log[key] for key in ('version', 'started_at_ms', 'width', 'height', 'fps')}}
            self._validate(owned)
            _atomic(self.active, owned)
            return {'status': 'registered', 'pid': process['pid'], 'display': display}

    def unregister(self, pidfile):
        """CLI calls before stop/discard, so relocation cannot race annotation."""
        try:
            with self._lock():
                owned, _ = _read(self.active, MAX_STATE)
                if owned['pidfile'] != _absolute(pidfile):
                    return {'status': 'skipped', 'reason': 'different_pidfile'}
                with _parent(self.active) as (directory, name):
                    os.unlink(name, dir_fd=directory)
                return {'status': 'unregistered'}
        except FileNotFoundError:
            return {'status': 'skipped', 'reason': 'not_registered'}

    def append_success(self, action, args, outcome, *, display, point=None, to_point=None):
        """Best effort, bounded, nonblocking; never changes the input result."""
        event = event_from_success(action, args, outcome, point=point, to_point=to_point)
        if event is None:
            return {'status': 'skipped', 'reason': 'not_a_complete_supported_input'}
        try:
            with self._lock():
                owned, active_identity = _read(self.active, MAX_STATE)
                if owned['display'] != display:
                    return {'status': 'skipped', 'reason': 'different_display'}
                log = self._validate(owned)
                for x, y in (('x', 'y'), ('to_x', 'to_y')):
                    if x in event and not (0 <= event[x] < log['width'] and 0 <= event[y] < log['height']):
                        raise RecordingError('Event is outside captured display')
                elapsed = time.time_ns() // 1_000_000 - log['started_at_ms']
                if not 0 <= elapsed <= MAX_AGE_MS:
                    raise RecordingError('Recording time outside bounded session')
                event['t_ms'] = elapsed
                log['events'].append(event)
                # Verify ownership again immediately before mutation. Every
                # supported lifecycle caller unregisters under this same lock.
                self._validate(owned)
                owned['events_identity'] = _atomic(owned['events'], log,
                    expected=owned['events_identity'], maximum=MAX_LOG)
                _atomic(self.active, owned, expected=active_identity)
                return {'status': 'appended', 'event_type': event['type'], 't_ms': elapsed}
        except FileNotFoundError:
            return {'status': 'skipped', 'reason': 'not_registered_or_stopped'}
        except BlockingIOError:
            return {'status': 'skipped', 'reason': 'annotation_lock_busy'}
        except (OSError, ValueError, KeyError, TypeError, StopIteration, OverflowError, RecursionError) as error:
            return {'status': 'skipped', 'reason': 'ownership_or_bound_check_failed', 'detail': str(error)[:160]}


def register_started(pidfile, **kwargs):
    return RecordingBridge().register_started(pidfile, **kwargs)


def unregister(pidfile):
    return RecordingBridge().unregister(pidfile)


def append_success(action, args, outcome, **kwargs):
    try:
        return RecordingBridge().append_success(action, args, outcome, **kwargs)
    except (OSError, ValueError) as error:
        return {'status': 'skipped', 'reason': 'registry_unavailable', 'detail': str(error)[:160]}
