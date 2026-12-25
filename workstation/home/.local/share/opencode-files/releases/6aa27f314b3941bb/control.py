"""One local operation layer. Ledger facts -> Registry/graph/views; filesystem owns bytes.

No daemon/database/scheduler. A process lock serializes operations; durable PREPARE
records and content checks decide recovery without guessing after a crash.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import copy
import ctypes
import errno
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import time

CLASSES = {'source', 'artifact', 'generated', 'runtime', 'scratch', 'cache', 'backup', 'archive', 'quarantine', 'external'}
STATES = {'managed': {'managed', 'archived', 'quarantined', 'tombstoned'},
          'archived': {'managed', 'archived', 'quarantined', 'tombstoned'},
          'quarantined': {'managed', 'archived', 'quarantined', 'tombstoned'}, 'tombstoned': {'managed', 'archived', 'tombstoned'}}
READ_ONLY = {'plan', 'review', 'reviewer', 'code-reviewer', 'security-auditor', 'test-auditor', 'research', 'explore', 'debugger'}
# doctor: how long folders nobody registered are counted in one run, how long a running operation is waited for, how many
# places the short report names for one code (a warning needs nobody, so fewer), and how many paths it gives for one place.
COUNT_SECONDS = 15
WRITER_SECONDS = 10
BRIEF_PLACES = {'critical': 12, 'warning': 4}
BRIEF_PATHS = 5
SCHEMA = json.loads(Path(__file__).with_name('control.schema.json').read_text())
# What a Registry was derived with: another version replays the Ledger once instead of trusting what this one derived.
DERIVED_BY = hashlib.sha256(Path(__file__).read_bytes() + Path(__file__).with_name('control.schema.json').read_bytes()).hexdigest()

class Conflict(ValueError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details

def inside(path, root):
    """Whether a canonical path is `root` or below it: Path.is_relative_to on every row took most of a registration."""
    return path == root or path.startswith(root + '/')

def facts(view):
    """A derived view without the Ledger position it was written at: a view stays right until what it says changes."""
    return {key: value for key, value in view.items() if key != 'source'} if isinstance(view, dict) else view

def finding_paths(finding):
    """The paths a doctor finding is about; a finding about the ledger or a whole view has none."""
    path = finding.get('path') or finding.get('message', '')
    return [path] if path.startswith('/') else finding.get('paths', [])

def regular_bytes(path):
    """A view's bytes. Something else in its place (a pipe, a folder) is said, never waited for."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Conflict('Not a regular file: ' + str(path))
        with open(fd, 'rb', closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)

class _PrepareStage:
    """Track only a staging directory created by this prepare attempt."""
    def __init__(self, store):
        self.store, self.path = store, None

    def create(self, op):
        # Keep an interrupted pre-PREPARE stage as evidence without letting
        # it block the same operation ID from retrying in a new directory.
        stage = self.store/'staging'/(op+'.'+secrets.token_hex(8))
        stage.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.path = stage
        return stage

    def abort(self, op):
        if self.path is not None:
            shutil.rmtree(self.path)
            sync_dir(self.path.parent)

def now():
    return datetime.now(timezone.utc).isoformat()

def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()

def checksum(value):
    return hashlib.sha256(encoded(value)).hexdigest()

def unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise Conflict('Duplicate JSON key: ' + key + '; inspect the conflicting record, never overwrite it')
        out[key] = value
    return out

def decode(data):
    return json.loads(data, object_pairs_hook=unique_pairs)

def validate(value, schema, location='$'):
    """The small schema subset used by control.schema.json; schema is the contract."""
    if '$ref' in schema:
        return validate(value, SCHEMA['$defs'][schema['$ref'].split('/')[-1]], location)
    if 'const' in schema and value != schema['const']:
        raise Conflict(location + ': wrong schema/authority version')
    if 'enum' in schema and value not in schema['enum']:
        raise Conflict(location + ': unsupported value ' + repr(value))
    kinds = schema.get('type', [])
    kinds = [kinds] if isinstance(kinds, str) else kinds
    actual = 'null' if value is None else 'boolean' if isinstance(value, bool) else 'integer' if isinstance(value, int) else 'string' if isinstance(value, str) else 'array' if isinstance(value, list) else 'object' if isinstance(value, dict) else 'invalid'
    if kinds and actual not in kinds:
        raise Conflict(location + ': expected ' + '/'.join(kinds))
    if actual == 'object':
        for key in schema.get('required', []):
            if key not in value:
                raise Conflict(location + ': missing ' + key)
        for key, item in value.items():
            rule = schema.get('properties', {}).get(key, schema.get('additionalProperties', True))
            if rule is False:
                raise Conflict(location + ': unexpected field ' + key)
            if isinstance(rule, dict):
                validate(item, rule, location + '.' + key)
    if actual == 'array':
        for index, item in enumerate(value):
            validate(item, schema.get('items', {}), location + '[' + str(index) + ']')
    if actual == 'string':
        if len(value) < schema.get('minLength', 0) or len(value) > schema.get('maxLength', 1 << 30) or ('pattern' in schema and not re.search(schema['pattern'], value)):
            raise Conflict(location + ': invalid string')
    if actual == 'integer' and value < schema.get('minimum', value):
        raise Conflict(location + ': value too small')

def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def atomic_json(path, value):
    atomic_bytes(path, encoded(value) + b'\n')

def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name('.' + path.name + '.' + secrets.token_hex(6) + '.tmp')
    try:
        with temp.open('xb') as stream:
            os.chmod(temp, 0o600)
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        temp.replace(path); sync_dir(path.parent)
    finally:
        if temp.exists():
            temp.unlink()

def actor():
    return {'name': os.environ.get('OPENCODE_WORKSPACE_AGENT') or 'uid:' + str(os.getuid()),
            'session_id': os.environ.get('OPENCODE_WORKSPACE_SESSION') or None,
            'tool_call_id': os.environ.get('OPENCODE_WORKSPACE_CALL') or None,
            'task_id': os.environ.get('OPENCODE_WORKSPACE_TASK') or None}

def failpoint(name, root):
    # Explicit fixtures only; never expose a process/environment-wide production kill switch.
    if Path(root).is_relative_to('/tmp') and (Path(root).parent/'.opencode-disposable-fixture').is_file() and os.environ.get('OPENCODE_CONTROL_FIXTURE') == '1' and os.environ.get('OPENCODE_CONTROL_FAILPOINT') == name:
        os._exit(86)

class Controller:
    def __init__(self, root):
        self.root = Path(os.path.abspath(root))
        self.store = self.root / 'control'
        self.ledger = self.store / 'operations.jsonl'
        self.registry = self.store / 'registry.json'
        self.seal = self.store / 'registry.seal'
        self.fragments = []
        # What the Ledger says now, its last event and its bytes so far. load() reads them, append() keeps them current.
        self.state = None; self.sequence = 0; self.tip = None; self.digest = hashlib.sha256(); self.size = 0; self.stamp = None
        self.loaded = 0  # the Ledger's length when it was last read
        # Rows changed by events the derived files do not show yet; None: not known, so all of them are written.
        self.behind = None
        self.together = self.owed = False  # inside batch(), and whether it has derived files to write

    @contextmanager
    def locked(self):
        if actor()['name'].lower() in READ_ONLY:
            raise Conflict('Read-only agent: managed mutation denied; use inspect/doctor/history/provenance')
        if self.store.is_symlink() or self.root.is_symlink():
            raise Conflict('Control/root symlink refused; keep the controller in its real owned directory')
        self.store.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock_fd = os.open(self.store / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not self.resume():
                self.replay(allow_fragments=True)
            if not self.sequence and not self.fragments:
                self.append('INIT', 'initialize', 'op_init_' + secrets.token_hex(16), {'workspace': {'id': 'ws_' + secrets.token_hex(16), 'root': str(self.root)}})
            yield

    def read(self):
        """The current state, without the lock."""
        # The Registry and its seal are two files: a reader between the two writes waits for the writer instead of replaying everything.
        if not self.resume() and not (self.wait_for_writer(WRITER_SECONDS) and self.resume()):
            self.replay()
        return self.state

    def resume(self):
        """Start from the Registry and read only what was appended to the Ledger since. False, and nothing changed here, unless the
        seal names exactly these Registry bytes and this controller, and the Ledger still begins with exactly the bytes the Registry
        was derived from: an edited or half-written Registry, one of another version and a changed Ledger are never an answer. The
        caller then replays everything, which also says what is wrong. (2026-12-22: a write replayed 14,500 operations five times,
        13 s, and a finished package did so for every file, up to an hour.)"""
        stamp = self.ledger_stamp()
        if self.state is not None and not self.fragments and stamp is not None and stamp == self.stamp:
            return True
        if self.ledger.is_symlink():
            return False
        try:
            raw = regular_bytes(self.registry); seal = json.loads(regular_bytes(self.seal))
            if seal != self.sealed(raw, seal.get('tip')):
                return False
            state = json.loads(raw); source = state['source']; digest = hashlib.sha256()
            with self.ledger.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                size, end = len(data), source['bytes']
                if end > size:
                    return False
                for start in range(0, end, 1 << 24):
                    digest.update(data[start:min(start + (1 << 24), end)])
                last = decode(data[data.rfind(b'\n', 0, end - 1) + 1:end]); tail = data[end:]
            if digest.hexdigest() != source['sha256'] or (last['event_id'], last['sequence']) != (seal['tip'], source['sequence']):
                return False
            events, fragments = self.events_in(tail, end, last['sequence'], last['event_id'])
            if fragments:
                return False
            changed = {change['after']['artifact_id'] for event in events for change in self.apply(state, event)}
            digest.update(tail)
            if events:
                state['source'] = {'sequence': events[-1]['sequence'], 'sha256': digest.hexdigest(), 'bytes': size}
                self.invariants(state, changed)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        self.keep(state, events[-1] if events else last, digest, size, stamp)
        self.fragments = []; self.behind = changed
        return True

    def replay(self, allow_fragments=False):
        """The current state from the whole Ledger."""
        stamp = self.ledger_stamp()
        events, self.fragments = self.read_events(allow_fragments)
        self.keep(self.fold(events), events[-1] if events else None, self.digest, self.size, stamp); self.behind = None

    def keep(self, state, last, digest, size, stamp):
        self.state, self.digest, self.size, self.stamp, self.loaded = state, digest, size, stamp, size
        self.sequence, self.tip = (last['sequence'], last['event_id']) if last else (0, None)

    @staticmethod
    def sealed(raw, tip):
        return {'schema': 'opencode.registry-seal/v1', 'registry': hashlib.sha256(raw).hexdigest(), 'derived_by': DERIVED_BY, 'tip': tip}

    def read_events(self, allow_fragments=False):
        if self.ledger.is_symlink():
            raise Conflict('Ledger symlink refused; preserve original history')
        self.digest, self.size = hashlib.sha256(), 0
        if not self.ledger.exists():
            return [], []
        data = self.ledger.read_bytes(); self.digest.update(data); self.size = len(data)
        events, unresolved = self.events_in(data)
        if unresolved and not allow_fragments:
            raise Conflict('LEDGER_FRAGMENT: incomplete uncommitted record; run reconcile --apply to retain and acknowledge its exact bytes')
        return events, unresolved

    @staticmethod
    def events_in(data, offset=0, sequence=0, tip=None):
        """The events in Ledger bytes that follow event `sequence` (its id is `tip`), and the fragments nothing acknowledged."""
        events, fragments, repaired = [], [], set()
        for raw in data.splitlines(keepends=True):
            try:
                event = decode(raw)
                validate(event, SCHEMA['$defs']['event'])
            except (ValueError, UnicodeDecodeError):
                fragments.append({'offset': offset, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
                offset += len(raw); continue
            if not raw.endswith(b'\n'):
                fragments.append({'offset': offset, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
                offset += len(raw); continue
            expected = checksum({k: v for k, v in event.items() if k != 'checksum'})
            if event['checksum'] != expected or event['sequence'] != sequence + 1 or event['prev_event_id'] != tip:
                raise Conflict('Ledger checksum/sequence/parent mismatch at byte ' + str(offset) + '; preserve history and review corruption')
            if fragments and any((f['offset'], f['sha256']) not in repaired for f in fragments) and event['phase'] != 'REPAIR':
                raise Conflict('Unacknowledged corruption inside Ledger history; preserve it for manual review')
            if event['phase'] == 'REPAIR':
                for fragment in event['data'].get('fragments', []):
                    if fragment not in fragments:
                        raise Conflict('Ledger repair does not match retained fragment bytes')
                    repaired.add((fragment['offset'], fragment['sha256']))
            events.append(event); offset += len(raw); sequence, tip = event['sequence'], event['event_id']
        return events, [f for f in fragments if (f['offset'], f['sha256']) not in repaired]

    def append(self, phase, action, operation_id, data, actor_info=None):
        seq = self.sequence + 1
        event = {'schema': 'opencode.operation/v1', 'sequence': seq,
                 'event_id': 'event_' + str(seq) + '_' + secrets.token_hex(6),
                 'prev_event_id': self.tip,
                 'timestamp': now(), 'operation_id': operation_id,
                 'transaction_id': 'tx_' + hashlib.sha256(operation_id.encode()).hexdigest()[:32],
                 'phase': phase, 'action': action, 'actor': actor_info or actor(), 'data': data}
        event['checksum'] = checksum(event)
        validate(event, SCHEMA['$defs']['event'])
        # Made before it is written: the Ledger is never rewritten, so an event that cannot follow the state must not get into it.
        state = {**self.state, **{part: dict(self.state[part]) for part in ('artifacts', 'pending', 'operations')}}
        changed = {change['after']['artifact_id'] for change in self.apply(state, event)}
        fd = os.open(self.ledger, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            raw = encoded(event) + b'\n'
            position = 0
            while position < len(raw):
                position += os.write(fd, raw[position:])
            os.fsync(fd)
        finally:
            os.close(fd)
        sync_dir(self.store)
        self.digest.update(raw); self.size += len(raw); self.sequence, self.tip = seq, event['event_id']; self.stamp = self.ledger_stamp()
        self.state = {**state, 'source': {'sequence': seq, 'sha256': self.digest.hexdigest(), 'bytes': self.size}}
        if self.behind is not None:
            self.behind |= changed
        return event

    def fold(self, events):
        state = {'schema': 'opencode.registry/v1', 'authority': 'derived-current-state; committed operation ledger owns workspace mutation facts',
                 'workspace': {}, 'source': {}, 'artifacts': {}, 'pending': {}, 'operations': {}}
        for event in events:
            self.apply(state, event)
        state['source'] = {'sequence': events[-1]['sequence'] if events else 0, 'sha256': self.digest.hexdigest(), 'bytes': self.size}
        self.invariants(state)
        return state

    @staticmethod
    def apply(state, event):
        """What one event makes of the state; the committed changes, if it committed any."""
        op = event['operation_id']; data = event['data']
        required={'INIT':{'workspace'},'PREPARE':{'changes','physical','paths','request_hash','actor','action'},'COMMIT':{'changes','result'},'ABORT':{'result'},'REPAIR':{'fragments'},'NOTE':set()}[event['phase']]
        if not required.issubset(data):raise Conflict('Ledger phase payload is incomplete: '+event['phase'])
        if 'changes' in data:
            if not isinstance(data['changes'],list):raise Conflict('Ledger changes must be a list')
            for change in data['changes']:
                if not isinstance(change,dict) or set(change)!={'before','after'}:raise Conflict('Invalid ledger change shape')
                validate(change['after'],SCHEMA['$defs']['artifact'])
                if change['before'] is not None:validate(change['before'],SCHEMA['$defs']['artifact'])
        if not state['workspace'] and event['phase'] not in ('INIT','REPAIR'):
            raise Conflict('Workspace identity INIT missing before operation history')
        if event['phase'] == 'INIT':
            if state['workspace']:
                raise Conflict('Multiple workspace identities in ledger')
            state['workspace'] = data['workspace']
        if event['phase'] == 'PREPARE':
            if op in state['pending'] or op in state['operations']:
                raise Conflict('Duplicate operation intent: ' + op)
            state['pending'][op] = data
        if event['phase'] == 'COMMIT':
            if op not in state['pending']:
                raise Conflict('Orphan commit without durable prepare: ' + op)
            for change in data['changes']:
                old, row = change['before'], change['after']
                actual = state['artifacts'].get(row['artifact_id'])
                if actual != old:
                    raise Conflict('Artifact precondition/revision conflict in ledger: ' + row['artifact_id'])
                if old and (row['revision'] != old['revision'] + 1 or row['created_at'] != old['created_at']):
                    raise Conflict('Invalid immutable identity/revision transition')
                if old and row['state'] not in STATES[old['state']]:
                    raise Conflict('Invalid lifecycle transition in ledger')
                validate(row, SCHEMA['$defs']['artifact'])
                state['artifacts'][row['artifact_id']] = row
            state['operations'][op] = data['result']; del state['pending'][op]
        if event['phase'] == 'ABORT':
            if op not in state['pending']:
                raise Conflict('Orphan abort: ' + op)
            state['operations'][op] = data['result']; del state['pending'][op]
        return data['changes'] if event['phase'] == 'COMMIT' else []

    def invariants(self, state, only=None):
        """What must hold of a state. With `only`, the rows a change touches: the others were checked when they were committed, nothing
        in the change can break what is asked of them alone, and doctor still checks every row."""
        paths, physical_objects = {}, {}
        if only is None:
            validate(state, SCHEMA['$defs']['registry']); rows = state['artifacts']
        else:
            rows = {key: state['artifacts'][key] for key in only}
            for key, row in state['artifacts'].items():
                if key in rows:
                    continue
                paths[row['canonical_path']] = key; physical = row['details'].get('physical', {})
                if not row['observe_only'] and physical.get('kind') == 'file':
                    physical_objects.setdefault((physical.get('device'), physical.get('inode')), []).append(row['canonical_path'])
        for key, row in rows.items():
            if only is not None:
                validate(row, SCHEMA['$defs']['artifact'])
            if key != row['artifact_id']:
                raise Conflict('Artifact identity/key mismatch')
            if row['kind'] == 'work_package' and not isinstance((row['details'].get('package') or {}).get('state'), str):
                raise Conflict('Work package row without its own facts; only new and migrate write one: ' + key)
            if row['observe_only'] != (row['class'] in ('source','runtime','external')):
                raise Conflict('Class/ownership conflict: source/runtime/external must stay observe-only')
            if row['class']=='generated' and not isinstance(row['provenance'].get('generator'),str):
                raise Conflict('Generated artifact needs an actual generator or literal UNKNOWN')
            if row['canonical_path'] in paths:
                raise Conflict('Duplicate canonical path; use link/observe instead of a second current object')
            paths[row['canonical_path']] = key
            if not row['observe_only']:
                try: self.owned(row['canonical_path'])
                except PermissionError:
                    # A previously registered inaccessible artifact is a per-path diagnostic.
                    # Mutation leaves still run owned() on their actual targets before touching them.
                    pass
                relative = Path(row['canonical_path']).relative_to(self.root)
                if relative.parts[0] == 'archive' and row['state'] != 'archived':
                    raise Conflict('Archive/active lifecycle conflict')
                if relative.parts[0] == 'quarantine' and row['state'] not in ('quarantined', 'tombstoned'):
                    raise Conflict('Quarantine lifecycle conflict')
                physical = row['details'].get('physical', {})
                if physical.get('kind') == 'file':
                    identity = (physical.get('device'), physical.get('inode'))
                    # Only a snapshot collision needs live confirmation: deleted inodes may be reused.
                    # Unreadable objects are diagnosed per artifact, never as a corrupt ledger fold.
                    for previous in physical_objects.get(identity, []):
                        try:
                            first = Path(previous).lstat()
                            current = Path(row['canonical_path']).lstat()
                        except OSError:
                            continue
                        if stat.S_ISREG(first.st_mode) and stat.S_ISREG(current.st_mode) and (first.st_dev, first.st_ino) == (current.st_dev, current.st_ino):
                            raise Conflict('Two artifact IDs claim one physical object; use a registered link')
                    physical_objects.setdefault(identity, []).append(row['canonical_path'])
        for key, row in state['artifacts'].items():
            if only is not None and not {key, row['supersedes'], row['superseded_by']} & rows.keys():
                continue
            if row['supersedes'] and state['artifacts'].get(row['supersedes'],{}).get('superseded_by')!=key:
                raise Conflict('Supersession forward/backward relationship mismatch')
            if row['superseded_by'] and state['artifacts'].get(row['superseded_by'],{}).get('supersedes')!=key:
                raise Conflict('Supersession backward/forward relationship mismatch')
            for ref in row['inputs'] + [r for r in (row['supersedes'], row['superseded_by'], row['project_id'], row['work_package_id']) if r]:
                if ref not in state['artifacts']:
                    raise Conflict('Dangling artifact relationship: ' + ref)
        visiting, done = set(), set()
        def visit(key):
            if key in visiting:
                raise Conflict('Artifact lineage/supersession cycle: ' + key)
            if key in done:
                return
            visiting.add(key)
            row = state['artifacts'][key]
            for ref in row['inputs'] + ([row['supersedes']] if row['supersedes'] else []):
                visit(ref)
            visiting.remove(key); done.add(key)
        for key in rows:
            visit(key)

    def owned(self, path):
        p = Path(os.path.abspath(path))
        try:
            rel = p.relative_to(self.root)
        except ValueError:
            raise Conflict('External/runtime paths are observe-only; organizer cannot mutate ' + str(p))
        if not rel.parts or rel.parts[0] not in ('work', 'archive', 'quarantine'):
            raise Conflict('Protected source/runtime/control path: use its original owner, not workspace mutation')
        # The Git guard protects repositories the organizer only observes. Inside work/ a repository belongs to the
        # package that made it, where POLICY.md promises that adding files is free, so it does not apply there; an
        # adopted repository stays observe-only through its registered class instead. archive/ and quarantine/ keep it.
        for parent in [p, *p.parents]:
            if parent == self.root:
                break
            if parent.is_symlink() and parent != p:
                raise Conflict('Symlink ancestor refused: ' + str(parent))
            if (parent / '.git').exists() and rel.parts[0] != 'work':
                raise Conflict('Git worktree is observe-only for the organizer: ' + str(parent) +
                               '. Change it with its own Git commands, not with a workspace lifecycle operation')
        return p

    @contextmanager
    def parent_fd(self, path, create=False):
        p = self.owned(path); rel = p.relative_to(self.root)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in rel.parts[:-1]:
                if create:
                    try:
                        os.mkdir(name, 0o700, dir_fd=fd); os.fsync(fd)
                    except FileExistsError:
                        pass
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd); fd = child
            yield fd, rel.parts[-1]
        finally:
            os.close(fd)

    def snapshot(self, path, observe_only=False):
        p = Path(path)
        try:
            st = p.lstat()
        except FileNotFoundError:
            return None
        if not any(test(st.st_mode) for test in (stat.S_ISREG, stat.S_ISLNK, stat.S_ISDIR)) and not observe_only:
            raise Conflict('Special device/socket/FIFO is not a managed durable artifact')
        result = {'device': st.st_dev, 'inode': st.st_ino, 'size': st.st_size, 'mtime_ns': st.st_mtime_ns,
                  'kind': 'link' if stat.S_ISLNK(st.st_mode) else 'directory' if stat.S_ISDIR(st.st_mode) else 'file', 'sha256': None}
        if stat.S_ISLNK(st.st_mode):
            result['target'] = os.readlink(p); result['sha256'] = checksum({'symlink': result['target']})
        if stat.S_ISREG(st.st_mode):
            if not observe_only and st.st_size > 64 * 1024 * 1024:
                raise Conflict('Managed file exceeds 64 MiB; register its immutable release receipt as an external reference')
            if observe_only and st.st_size > 64 * 1024 * 1024:
                return result
            # A regular file may be replaced with a FIFO between lstat and
            # open. Nonblocking open plus fstat refuses it before any read.
            try:fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except PermissionError:
                if observe_only:return {**result,'verification':'NOT_PROVEN_UNREADABLE_CONTENT'}
                raise
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
                    raise Conflict('Path changed during inspection; retry from stable bytes')
                result['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest(); after = os.fstat(stream.fileno())
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                raise Conflict('File changed during inspection; retry after the producer settles')
        return result

    def row(self, path, kind='file', category='artifact', **extra):
        if category not in CLASSES:
            raise Conflict('Unknown physical/retention class')
        who = actor(); timestamp = now()
        value = {'artifact_id': 'art_' + secrets.token_hex(16), 'kind': kind, 'class': category,
                 'logical_name': Path(path).name, 'canonical_path': str(path), 'state': 'managed', 'revision': 1,
                 'created_at': timestamp, 'updated_at': timestamp, 'content_hash': None,
                 'observe_only': category in ('source', 'runtime', 'external'), 'required': True,
                 'producer': who['name'], 'session_id': who['session_id'], 'task_id': who['task_id'],
                 'project_id': None, 'work_package_id': None, 'inputs': [], 'supersedes': None, 'superseded_by': None,
                 'provenance': {'origin': 'observed-adoption', 'generator': 'UNKNOWN'}, 'details': {}}
        value.update(extra); validate(value, SCHEMA['$defs']['artifact'])
        return value

    def identity(self, state, artifact_id, expect=None, mutable=False):
        if artifact_id not in state['artifacts']:
            raise Conflict('Unknown artifact ID; inspect/register its exact source first')
        row = state['artifacts'][artifact_id]
        if expect is not None and row['revision'] != expect:
            raise Conflict('STALE_REVISION: inspect this artifact, then retry with its current revision')
        if mutable and row['observe_only']:
            raise Conflict('External/source/runtime reference is observe-only; preserve original owner and location')
        return row

    @staticmethod
    def drift_recovery(row, found):
        """The exact way out of a refusal over changed bytes, only where accept() would take it."""
        if found and found['kind']=='file' and row['state']=='managed' and not row['observe_only'] and not row['kind'].startswith('handoff-'):
            return f"opencode-files accept {row['artifact_id']} --expect {row['revision']} --reason 'the current bytes are intended'"
        return None

    def drift_conflict(self, row, found, refused, **details):
        """Refuse over changed bytes. Saying how to accept never accepts: only the named command does that."""
        command = self.drift_recovery(row, found)
        seen = found['sha256'] if found and found['sha256'] else f"a {found['kind']}" if found else 'nothing (the file is missing)'
        way_out = (f"If the current bytes are intended, run exactly: {command} . Accepting records the current bytes as intended, as revision "
                   f"{row['revision'] + 1} with an unknown writer and the previous hash; it changes no file. Otherwise restore the earlier version from its checkpoint or Trace."
                   if command else 'opencode-files accept does not apply to this object in this state: restore it from its checkpoint or Trace, or through its owner.')
        return Conflict(f"BYTES_DRIFT: {refused}: {row['canonical_path']} changed outside the workspace ledger. "
                        f"Expected sha256 {row['content_hash']} (revision {row['revision']}), found {seen}. {way_out}",
                        {'artifact_id': row['artifact_id'], 'revision': row['revision'], 'path': row['canonical_path'],
                         'expected_sha256': row['content_hash'], 'observed_sha256': found['sha256'] if found else None,
                         **({'recovery_command': command} if command else {}), **details})

    def operation_id(self, request, explicit=None):
        if explicit:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}', explicit):
                raise Conflict('operation_id must be 1..160 plain ID characters')
            return explicit
        who = actor()
        if who['session_id'] and who['tool_call_id']:
            return 'op_native_' + checksum({'session': who['session_id'], 'call': who['tool_call_id'], 'request': request})[:32]
        return 'op_' + secrets.token_hex(16)

    def run(self, action, request, prepare, operation_id=None, native=False, _package_guard=None, _abort_prepare=None):
        op = self.operation_id({'action': action, **request}, operation_id)
        with self.locked():
            if self.fragments:
                raise Conflict('Unacknowledged ledger fragment; run reconcile --apply before mutation')
            state = self.state
            if _package_guard is not None:
                root,expected=_package_guard
                actual={r['canonical_path']:r for r in state['artifacts'].values() if inside(r['canonical_path'],str(root))}
                if actual!=expected:
                    raise Conflict('Package registry changed during collection; retry from a fresh snapshot')
            request_hash = checksum({'action': action, **request})
            if op in state['operations']:
                result = state['operations'][op]
                if result['request_hash'] != request_hash:
                    raise Conflict('IDEMPOTENCY_KEY_REUSED: same operation ID has a different request')
                return {**result, 'idempotent_replay': True}
            if op in state['pending']:
                if state['pending'][op]['request_hash'] != request_hash:
                    raise Conflict('IDEMPOTENCY_KEY_REUSED with a different pending request')
                if native:
                    return {'status': 'PREPARED', 'operation_id': op}
                return self.recover_one(state, op)
            try:
                plan = prepare(state, op)
                self.proposed(plan['changes'], 'Invalid prepare before-image')
                locked_paths = {p for held in state['pending'].values() for p in held.get('paths', [])}
                if any(Path(p).is_relative_to(held) or Path(held).is_relative_to(p) for held in locked_paths for p in plan['paths']):
                    owners = [key for key, held in state['pending'].items() if any(
                        Path(p).is_relative_to(locked) or Path(locked).is_relative_to(p)
                        for locked in held.get('paths', []) for p in plan['paths'])]
                    raise Conflict(f"ARTIFACT_BUSY: operation {', '.join(owners[:3])} owns this artifact and did not finish; "
                                   'this write did not start. Run opencode-files reconcile --apply, then retry; do not copy it under a new name')
            except BaseException as original_error:
                if _abort_prepare is not None:
                    try:_abort_prepare(op)
                    except Exception as cleanup_error:raise original_error from cleanup_error
                raise
            plan.update(request_hash=request_hash, actor=actor(), action=action)
            self.append('PREPARE', action, op, plan)
            failpoint('after_prepare', self.root)
            if native:
                # The derived files are written when it is finished, moments from now; until then a read finds it in the Ledger. After a
                # replay they are written at once: the seal spares its finish, and every reader, another one.
                if self.behind is None:
                    self.project()
                return {'status': 'PREPARED', 'operation_id': op}
            try:
                self.perform(plan)
                failpoint('after_filesystem', self.root)
                return self.commit(op, plan)
            except BaseException:
                # PREPARE remains durable. Recovery checks actual before/after bytes; it never blindly reruns.
                self.project()
                raise

    def proposed(self, changes, refusal):
        """The current state with these changes made, checked before anything is written."""
        artifacts = dict(self.state['artifacts'])
        for change in changes:
            key = change['after']['artifact_id']
            if artifacts.get(key) != change['before']:
                raise Conflict(refusal)
            artifacts[key] = change['after']
        state = {**self.state, 'artifacts': artifacts}
        self.invariants(state, [change['after']['artifact_id'] for change in changes])
        return state

    def perform(self, plan):
        for item in plan['physical']:
            kind = item['kind']
            if kind in ('none', 'native'):
                continue
            source, target = Path(item['from']), Path(item['to'])
            if kind != 'replace' and self.snapshot(target) is not None:
                raise Conflict('Destination already exists; preserve the occupant and choose another path')
            if kind == 'replace' and self.snapshot(target) != item['before']:
                raise Conflict('Derived output changed before replacement; preserve it and inspect the conflict')
            @contextmanager
            def legacy_home_parent():
                if target.parent != self.root.parent:
                    raise Conflict('Legacy restore destination must be the original home-level artifact')
                fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    yield fd, target.name
                finally:
                    os.close(fd)
            with (legacy_home_parent() if kind=='legacy-restore' else self.parent_fd(target, create=True)) as (target_fd, target_name):
                if kind == 'link':
                    os.symlink(item['target'], target_name, dir_fd=target_fd); os.fsync(target_fd)
                elif kind in ('rename', 'publish', 'package', 'legacy-import', 'legacy-restore', 'replace'):
                    if kind == 'rename':
                        self.owned(source)
                    # renameat2 closes the check/rename overwrite race. Staging is private controller custody.
                    @contextmanager
                    def staged_parent():
                        fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        try:
                            yield fd, source.name
                        finally:
                            os.close(fd)
                    with (self.parent_fd(source) if kind in ('rename','legacy-restore') else staged_parent()) as (source_fd, source_name):
                        libc = ctypes.CDLL(None, use_errno=True)
                        if libc.renameat2(source_fd, os.fsencode(source_name), target_fd, os.fsencode(target_name), 0 if kind=='replace' else 1):
                            code = ctypes.get_errno(); raise OSError(code, os.strerror(code))
                        os.fsync(source_fd); os.fsync(target_fd)

    def commit(self, op, plan, native=False):
        changes = copy.deepcopy(plan['changes'])
        for change in changes:
            row = change['after']
            # Retiring an observe-only reference changes only its requirement
            # metadata; the external owner may already have removed the file.
            if plan['action'] in ('reference.retire','reference.require') and row['observe_only']:
                continue
            found = self.snapshot(row['canonical_path'], row['observe_only'])
            if found is None:
                raise Conflict('Required object missing after mutation; keep PREPARE and run reconcile')
            expected = row['content_hash']
            if expected is not None and found['sha256'] != expected and not native:
                raise Conflict('Post-write checksum mismatch; preserve bytes and resolve the pending operation')
            row['content_hash'] = found['sha256']
            row['details']['physical'] = found
        self.proposed(changes, 'Artifact changed before commit; preserve the prepared operation')
        result = {'status': 'COMMITTED', 'operation_id': op, 'transaction_id': 'tx_' + hashlib.sha256(op.encode()).hexdigest()[:32],
                  'request_hash': plan['request_hash'], 'artifacts': [c['after'] for c in changes],
                  'trace_ref': {k: v for k, v in plan['actor'].items() if k in ('session_id', 'tool_call_id', 'task_id')},
                  'meaning': 'workspace mutation committed; no execution-task completion or memory adoption asserted', 'ledger_sequence':self.sequence+1}
        self.append('COMMIT', plan['action'], op, {'changes': changes, 'result': result}, plan['actor'])
        failpoint('after_commit', self.root)
        if plan['action'] == 'projection.rebuild':
            self.behind = None
        self.project()
        return result

    @contextmanager
    def batch(self):
        """Many operations in a row, such as a package's files: each is committed by itself, the derived files are written once at the end.
        A crash before that leaves them behind the Ledger, which every read makes up for."""
        if self.together:
            yield; return
        self.together, self.owed = True, False
        try:
            yield
        finally:
            self.together = False
            if self.owed:
                with self.locked():
                    self.project()

    def project(self):
        """Write what readers of files see: the package views and the graph where the rows they show changed, then the sealed Registry."""
        if self.together:
            self.owed = True; return
        rows = [row for row in self.state['artifacts'].values() if self.behind is None or row['artifact_id'] in self.behind]
        self.package_views(row for row in rows if row['kind'] == 'work_package')
        if rows or self.behind is None:
            atomic_json(self.root / 'graph.json', self.graph(self.state))
        # Last: what is appended since the Registry is what the views may lack, so a crash on the way is made up for by the next operation.
        # In the order of the Ledger, so that a state read from here is the replayed one in every respect.
        raw = json.dumps(self.state, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
        atomic_bytes(self.registry, raw); atomic_json(self.seal, self.sealed(raw, self.tip))
        self.behind = set()

    def graph(self, state=None):
        state = state or self.read()
        nodes = [{'id': key, 'class': row['class'], 'kind': row['kind'], 'state': row['state'],
                  'canonical_path': row['canonical_path'], 'task_ref': {'authority': 'SuperTask', 'id': row['task_id'], 'state': 'UNKNOWN' if row['task_id'] else 'UNBOUND'}}
                 for key, row in sorted(state['artifacts'].items())]
        edges = [{'from': key, 'to': parent, 'relation': relation}
                 for key, row in sorted(state['artifacts'].items())
                 for relation, refs in [('input', row['inputs']), ('supersedes', [row['supersedes']] if row['supersedes'] else [])] for parent in refs]
        packages = {r['artifact_id']: r for r in state['artifacts'].values() if r['kind'] == 'work_package'}
        order, done = [], set()
        def visit(key):
            if key in done:
                return
            for parent in packages[key]['inputs']:
                if parent in packages:
                    visit(parent)
            done.add(key); order.append(packages[key]['canonical_path'])
        for key in sorted(packages):
            visit(key)
        return {'schema': 'opencode.files-graph/v1', 'authority': 'derived-only; Registry relationships, not execution task state',
                'source': state['source'], 'artifact_nodes': nodes, 'artifact_edges': edges,
                'nodes': [{'id': r['canonical_path'], 'artifact_id': key, 'work_package_status': r['details']['package']['state'],
                           'task_ref': {'authority': 'SuperTask', 'id': r['task_id'], 'state': 'UNKNOWN' if r['task_id'] else 'UNBOUND'}} for key, r in sorted(packages.items())],
                'edges': [{'from': row['canonical_path'], 'depends_on': packages[parent]['canonical_path']}
                          for row in packages.values() for parent in row['inputs'] if parent in packages],
                'dependency_order': order}

    def recover_one(self, state, op):
        plan = state['pending'][op]
        native = [item for item in plan['physical'] if item['kind'] == 'native']
        if native and all(self.snapshot(item['to']) == item['before'] for item in native):
            result = {'status': 'ABORTED', 'operation_id': op, 'request_hash': plan['request_hash'], 'reason': 'native leaf did not change bytes'}
            self.append('ABORT', plan['action'], op, {'result': result}, plan['actor']); self.project(); return result
        for item in plan['physical']:
            if item['kind'] in ('rename', 'publish', 'package', 'legacy-import', 'legacy-restore', 'replace'):
                before = self.snapshot(item['from']); after = self.snapshot(item['to'])
                if after is not None and before is None and after.get('sha256') == item['snapshot'].get('sha256') and after.get('inode') == item['snapshot'].get('inode'):
                    continue
                if before == item['snapshot'] and after is None:
                    self.perform({'physical': [item]}); continue
                if item['kind']=='replace' and before==item['snapshot'] and after==item['before']:
                    self.perform({'physical':[item]}); continue
                raise Conflict('RECOVERY_CONFLICT: both/neither objects or changed bytes; preserve files and inspect operation ' + op)
            if item['kind'] == 'link':
                actual = self.snapshot(item['to'])
                if actual is None:
                    self.perform({'physical': [item]}); continue
                if actual.get('target') != item['target']:
                    raise Conflict('RECOVERY_CONFLICT: link destination changed')
            if item['kind'] == 'native':
                actual = self.snapshot(item['to'])
                if not actual or not item.get('expected_hash') or actual['sha256'] != item['expected_hash']:
                    raise Conflict('RECOVERY_CONFLICT: native write outcome is ambiguous; use original checkpoint/Trace evidence, never overwrite')
        return self.commit(op, plan)

    def mutate(self, action, artifact_id, expect, destination=None, operation_id=None, **options):
        request = {'artifact_id': artifact_id, 'expect': expect, 'destination': destination, **options}
        def prepare(state, op):
            old = self.identity(state, artifact_id, expect, mutable=True)
            if old['kind'] == 'work_package':
                raise Conflict('Work package is a container; close it with finish, keep source/worktree locations stable')
            row = copy.deepcopy(old); source = self.owned(old['canonical_path']); snapshot = self.snapshot(source)
            if snapshot is None or snapshot['sha256'] != old['content_hash']:
                raise self.drift_conflict(old, snapshot, f'{action} refused, nothing moved')
            if action == 'move':
                target = self.owned(destination)
            elif action == 'archive':
                if old['state'] != 'managed':
                    raise Conflict('Only managed artifacts can be archived; inspect current lifecycle')
                target = self.root / 'archive/managed' / artifact_id / source.name; row['state'] = 'archived'
            elif action in ('quarantine', 'tombstone'):
                target = self.root / 'quarantine' / artifact_id / source.name; row['state'] = 'quarantined' if action == 'quarantine' else 'tombstoned'
            elif action == 'restore':
                if old['state'] == 'managed':
                    raise Conflict('Artifact is already managed; use move for an explicit relocation')
                target = self.owned(destination or old['details'].get('restore_path', old['details'].get('origin_path', '')))
                row['state'] = 'managed' if destination else old['details'].get('restore_state', 'managed')
            else:
                raise Conflict('Unsupported lifecycle action')
            if row['state'] not in STATES[old['state']]:
                raise Conflict('Illegal lifecycle transition')
            if action == 'move' and old['state'] != 'managed':
                raise Conflict('Use restore for archived/quarantined artifacts')
            row['canonical_path'] = str(target); row['revision'] += 1; row['updated_at'] = now()
            if action != 'restore':
                row['details'].setdefault('origin_path', str(source))
            if action in ('archive', 'quarantine', 'tombstone'):
                row['details']['restore_path'] = str(source); row['details']['restore_state'] = old['state']
            if any(r['canonical_path'] == str(target) for key, r in state['artifacts'].items() if key != artifact_id):
                raise Conflict('Destination claimed by another artifact ID')
            if target == source and action != 'tombstone':
                raise Conflict('No lifecycle/path change requested')
            if target != source and self.snapshot(target) is not None:
                raise Conflict('Destination occupied; nothing was moved')
            physical = [{'kind': 'none'}] if target == source else [{'kind': 'rename', 'from': str(source), 'to': str(target), 'snapshot': snapshot}]
            return {'paths': [str(source), str(target)], 'changes': [{'before': old, 'after': row}], 'physical': physical}
        return self.run(action, request, prepare, operation_id)

    def register(self, path, kind='file', category='artifact', operation_id=None, source=None, provenance=None, _package_guard=None, **details):
        if category in ('scratch','cache'):
            raise Conflict('Ephemeral scratch/cache is not a durable Registry object; keep it in tmp/build, or explicitly publish as artifact/generated/backup')
        # Only new writes a package's own facts. A row of this kind without them commits and then breaks every later
        # status, mutation and doctor, for good: the ledger is never rewritten.
        if kind == 'work_package':
            raise Conflict('A work package is allocated with opencode-files new; an existing folder cannot be registered as one')
        path = str(Path(os.path.abspath(path)))
        request = {'path': path, 'kind': kind, 'class': category, 'source': source, 'provenance': provenance, 'details': details}
        stage = _PrepareStage(self.store)
        def prepare(state, op):
            nonlocal provenance
            observe = category in ('source', 'runtime', 'external')
            if not observe:
                self.owned(path)
            existing = next((r for r in state['artifacts'].values() if r['canonical_path'] == path), None)
            if existing:
                raise Conflict('ALREADY_REGISTERED: use artifact ID ' + existing['artifact_id'] + '; do not create a duplicate identity')
            if provenance is None and category=='source':
                git=subprocess.run(['git','-C',path if Path(path).is_dir() else str(Path(path).parent),'rev-parse','HEAD'],capture_output=True,text=True,timeout=5)
                provenance={'origin':'source-reference','generator':'Git' if git.returncode==0 else 'UNKNOWN','git_revision':git.stdout.strip() if git.returncode==0 else None}
            contexts=[r for r in state['artifacts'].values() if r['kind']=='work_package' and inside(path,r['canonical_path'])]
            context=max(contexts,key=lambda r:len(r['canonical_path'])) if contexts else None
            row = self.row(path, kind, category, provenance=provenance or {'origin': 'existing-file-adoption', 'generator': 'UNKNOWN'},
                           work_package_id=details.get('package') or (context['artifact_id'] if context else None), project_id=context['project_id'] if context else None, details={k: v for k, v in details.items() if k != 'package'})
            if Path(path).is_relative_to(self.root / 'archive'):
                row['state'] = 'archived'
            if source:
                payload = stage.create(op) / 'payload'
                original = self.snapshot(source, True)
                if not original or original['kind'] != 'file' or original['size'] > 64 * 1024 * 1024:
                    raise Conflict('Source must be a stable regular file up to 64 MiB')
                with Path(source).open('rb') as src, payload.open('xb') as dst:
                    os.chmod(payload, 0o600)
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
                    dst.flush(); os.fsync(dst.fileno())
                staged = self.snapshot(payload, True)
                if staged['sha256'] != original['sha256']:
                    raise Conflict('Input changed while staging; retry from settled bytes')
                sync_dir(payload.parent)
                row['content_hash'] = staged['sha256']; row['provenance']['input_snapshot'] = {'path': str(source), 'sha256': original['sha256']}
                row['provenance']['origin'] = 'generated-from-input'
                physical = [{'kind': 'publish', 'from': str(payload), 'to': path, 'snapshot': staged}]
            else:
                found = self.snapshot(path, observe)
                if found is None:
                    raise Conflict('File is missing; create it in scratch and use register --from')
                if found['kind'] == 'directory' and not observe and kind not in ('work_package','legacy-report'):
                    raise Conflict('Directories are source/external references or work package containers; do not adopt a mutable tree as one file')
                if found['kind'] == 'link' and not observe:
                    raise Conflict('Adopt symlinks as external references or create them with link <artifact-id>')
                if found['kind'] == 'file' and not observe and any(r['details'].get('physical', {}).get('inode') == found['inode'] and r['details'].get('physical', {}).get('device') == found['device'] and not r['observe_only'] for r in state['artifacts'].values()):
                    raise Conflict('Physical object already has an artifact identity; use link')
                row['content_hash'] = found['sha256']; physical = [{'kind': 'none'}]
            return {'paths': [path], 'changes': [{'before': None, 'after': row}], 'physical': physical}
        return self.run('create' if source else 'register', request, prepare, operation_id, _package_guard=_package_guard, _abort_prepare=stage.abort)

    def accept(self, artifact_id, expect, reason, operation_id=None, _package_guard=None):
        """Explicitly accept observed drift; never infer a producer or silently bless it in reconcile."""
        request={'artifact_id':artifact_id,'expect':expect,'reason':reason}
        def prepare(state,op):
            old=self.identity(state,artifact_id,expect,mutable=True)
            if old['kind'].startswith('handoff-') or old['state']!='managed':
                raise Conflict('Derived/lifecycle object cannot accept arbitrary bytes; restore/rebuild through its owner')
            found=self.snapshot(old['canonical_path'])
            if not found or found['kind']!='file':raise Conflict('Accept requires an existing regular file')
            row=copy.deepcopy(old);row['revision']+=1;row['updated_at']=now();row['content_hash']=found['sha256']
            row['provenance']={'origin':'explicit-drift-acceptance','generator':'UNKNOWN','reason':reason,'previous_hash':old['content_hash']}
            return {'paths':[row['canonical_path']],'changes':[{'before':old,'after':row}],'physical':[{'kind':'none'}]}
        return self.run('accept.observed-bytes',request,prepare,operation_id,_package_guard=_package_guard)

    def retire_reference(self, artifact_id, expect, reason, operation_id=None):
        """Explicitly stop requiring an external reference without modifying its owner."""
        if not isinstance(reason,str) or not reason.strip() or len(reason)>4096:
            raise Conflict('Reference retirement requires a nonempty bounded reason')
        request={'artifact_id':artifact_id,'expect':expect,'reason':reason}
        def prepare(state,op):
            old=self.identity(state,artifact_id,expect)
            if not old['observe_only'] or old['state'] not in ('managed','archived') or not old['required']:
                raise Conflict('Only a required observe-only reference can be retired')
            row=copy.deepcopy(old);row['required']=False;row['revision']+=1;row['updated_at']=now()
            row['details']['reference_retirement']={'reason':reason,'at':row['updated_at']}
            return {'paths':[row['canonical_path']],'changes':[{'before':old,'after':row}],'physical':[{'kind':'none'}]}
        return self.run('reference.retire',request,prepare,operation_id)

    def require_reference(self, artifact_id, expect, reason, operation_id=None):
        """Explicitly require an existing observe-only reference again, without reading it."""
        if not isinstance(reason,str) or not reason.strip() or len(reason)>4096:
            raise Conflict('Requiring a reference needs a nonempty bounded reason')
        request={'artifact_id':artifact_id,'expect':expect,'reason':reason}
        def prepare(state,op):
            old=self.identity(state,artifact_id,expect)
            if not old['observe_only'] or old['state'] not in ('managed','archived') or old['required']:
                raise Conflict('Only a retired observe-only reference can be required again')
            try:info=Path(old['canonical_path']).lstat()
            except (FileNotFoundError,NotADirectoryError):
                raise Conflict('External reference is missing; restore it with its original owner first') from None
            original=(old.get('details',{}).get('physical') or {}).get('kind')
            valid={'file':stat.S_ISREG,'link':stat.S_ISLNK,'directory':stat.S_ISDIR}
            if original not in valid or not valid[original](info.st_mode):
                raise Conflict('External reference type differs from its recorded identity')
            row=copy.deepcopy(old);row['required']=True;row['revision']+=1;row['updated_at']=now()
            row['details']['reference_requirement']={'reason':reason,'at':row['updated_at']}
            return {'paths':[row['canonical_path']],'changes':[{'before':old,'after':row}],'physical':[{'kind':'none'}]}
        return self.run('reference.require',request,prepare,operation_id)

    def relate(self, artifact_id, expect, inputs=None, supersedes=None, operation_id=None):
        request = {'artifact_id': artifact_id, 'expect': expect, 'inputs': inputs, 'supersedes': supersedes}
        def prepare(state, op):
            old = self.identity(state, artifact_id, expect); row = copy.deepcopy(old)
            row['inputs'] = inputs if inputs is not None else row['inputs']; row['revision'] += 1; row['updated_at'] = now()
            changes = [{'before': old, 'after': row}]
            if supersedes:
                if old['supersedes']:
                    raise Conflict('Artifact already declares a predecessor; preserve its lineage and create a new artifact for a different replacement')
                previous = self.identity(state, supersedes)
                if previous['superseded_by']:
                    raise Conflict('Previous artifact already has a replacement')
                prior = copy.deepcopy(previous); prior['superseded_by'] = artifact_id; prior['revision'] += 1; prior['updated_at'] = now()
                row['supersedes'] = supersedes; changes.append({'before': previous, 'after': prior})
            return {'paths': [c['after']['canonical_path'] for c in changes], 'changes': changes, 'physical': [{'kind': 'none'}]}
        return self.run('supersede' if supersedes else 'relate', request, prepare, operation_id)

    def link(self, artifact_id, destination, operation_id=None):
        target = str(self.owned(destination)); request = {'artifact_id': artifact_id, 'destination': target}
        def prepare(state, op):
            original = self.identity(state, artifact_id)
            row = self.row(target, 'link', 'generated', inputs=[artifact_id], provenance={'origin': 'workspace-link', 'generator': 'controller'})
            row['content_hash'] = checksum({'symlink': original['canonical_path']})
            return {'paths': [target], 'changes': [{'before': None, 'after': row}],
                    'physical': [{'kind': 'link', 'from': '', 'to': target, 'target': original['canonical_path']}]}
        return self.run('link', request, prepare, operation_id)

    @staticmethod
    def package_facts(row):
        meta = row['details']['package']
        return {'schema': 'opencode.task/v1', 'authority': 'derived-work-package-view; execution task state belongs to SuperTask',
                'artifact_id': row['artifact_id'], 'directory': row['canonical_path'],
                'created': row['created_at'], 'updated': row['updated_at'], **meta,
                'task_ref': {'authority': 'SuperTask', 'id': row['task_id'], 'state': 'UNKNOWN' if row['task_id'] else 'UNBOUND'}}

    def package_views(self, rows):
        # A session's view is its package that changed last.
        for row in sorted(rows, key=lambda row: row['updated_at']):
            value = {**self.package_facts(row), 'source': self.state['source']}; directory = Path(row['canonical_path'])
            if directory.is_dir() and not directory.is_symlink():
                atomic_json(directory / 'task.json', value)
                if value.get('session'):
                    atomic_json(self.root / '.sessions' / (hashlib.sha256(value['session'].encode()).hexdigest() + '.json'), value)

    def package_new(self, slug, session='', project='', operation_id=None):
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', slug):
            raise Conflict('Use a short lowercase slug, e.g. editor-repair')
        project_row=None
        if project and Path(project).exists():
            project=str(Path(project).resolve())
            project_row=next((r for r in self.read()['artifacts'].values() if r['canonical_path']==project),None) if self.ledger.exists() else None
            if not project_row:project_row=self.register(project,'project','source')['artifacts'][0]
        request = {'slug': slug, 'session': session, 'project': project}
        stage = _PrepareStage(self.store)
        def prepare(state, op):
            held = next((r for r in state['artifacts'].values() if r['kind'] == 'work_package'
                         and session and r['details']['package']['session'] == session
                         and r['details']['package']['slug'] == slug and r['details']['package']['project'] == project
                         and r['details']['package']['state'] == 'active'), None)
            if held:
                return {'paths': [], 'changes': [], 'physical': [{'kind': 'none'}], 'existing_package': held['artifact_id']}
            directory = self.root / 'work' / (datetime.now().astimezone().strftime('%Y-%m-%d') + '-' + slug + '-' + secrets.token_hex(3))
            row = self.row(str(directory), 'work_package', 'artifact', session_id=session or None,project_id=project_row['artifact_id'] if project_row else None,
                           provenance={'origin': 'workspace-package', 'generator': 'controller'},
                           details={'package': {'slug': slug, 'session': session, 'project': project, 'state': 'active', 'deliverables': [], 'depends_on': []}})
            payload = stage.create(op) / 'package'; payload.mkdir(mode=0o700)
            for name in ('source', 'ops', 'logs', 'evidence', 'backups', 'build', 'deliverables', 'tmp'):
                (payload / name).mkdir(mode=0o700)
            sync_dir(payload); sync_dir(payload.parent)
            return {'paths': [str(directory)], 'changes': [{'before': None, 'after': row}],
                    'physical': [{'kind': 'package', 'from': str(payload), 'to': str(directory), 'snapshot': self.snapshot(payload, True)}]}
        result = self.run('package.new', request, prepare, operation_id, _abort_prepare=stage.abort)
        state = self.read()
        rows = [r for r in result.get('artifacts', []) if r['kind'] == 'work_package']
        if not rows:
            rows = [r for r in state['artifacts'].values() if r['kind'] == 'work_package' and session
                    and r['details']['package']['session'] == session and r['details']['package']['slug'] == slug
                    and r['details']['package']['project'] == project and r['details']['package']['state'] == 'active']
        return {**self.package_value(rows[0], result),'layout':{'source':'isolated source checkout','ops':'operation/check/rollback scripts','logs':'activity/execution logs','evidence':'test/acceptance receipts','backups':'private preimages plus original path','build':'ephemeral build output','tmp':'scratch and producer internal outputs before register','deliverables':'final user-facing reports/files'}}

    def package_value(self, row, operation=None):
        value = {'schema': 'opencode.task/v1', 'authority': 'derived-work-package-view; SuperTask owns execution task state',
                 'artifact_id': row['artifact_id'], 'directory': row['canonical_path'], 'created': row['created_at'],
                 **row['details']['package'],
                 'task_ref': {'authority': 'SuperTask', 'id': row['task_id'], 'state': 'UNKNOWN' if row['task_id'] else 'UNBOUND'}}
        if operation:
            value['operation_id'] = operation['operation_id']
        return value

    def package_at(self, directory, state=None):
        state = state or self.read(); path = str(Path(directory).resolve(strict=True))
        row = next((r for r in state['artifacts'].values() if r['canonical_path'] == path and r['kind'] == 'work_package'), None)
        if not row:
            raise Conflict('Work package is not registered; run migrate --apply for legacy metadata first')
        return row

    def open_writers(self):
        held=set()
        for proc in Path('/proc').iterdir():
            if not proc.name.isdigit():continue
            try:
                if proc.stat().st_uid!=os.getuid():continue
                for fd in (proc/'fd').iterdir():
                    try:
                        info=(proc/'fdinfo'/fd.name).read_text()
                        flags=int(next(line.split()[1] for line in info.splitlines() if line.startswith('flags:')),8)
                        if flags & os.O_ACCMODE:
                            st=fd.stat()
                            if stat.S_ISREG(st.st_mode):held.add((st.st_dev,st.st_ino))
                    except (OSError,StopIteration,ValueError):pass
            except OSError:pass
        return held

    def collect_package(self, directory, refresh=False):
        """Explicitly adopt settled generated outputs; unknown generator stays UNKNOWN."""
        with self.batch():
            return self._collect_package(directory, refresh)

    def _collect_package(self, directory, refresh):
        state=self.read(); package=self.package_at(directory,state); writers=self.open_writers()
        root=Path(package['canonical_path'])
        # Keep a point-in-time index rather than replaying the entire ledger
        # for each already-registered file. Own writes replace their rows in
        # the expected snapshot; a final read detects concurrent registry edits.
        expected={r['canonical_path']:r for r in state['artifacts'].values() if inside(r['canonical_path'],str(root))}
        categories=('ops', 'logs', 'evidence', 'backups', 'deliverables', 'plans')
        def require_registered_files():
            # A directory scan cannot discover an already-deleted artifact.
            # Check required managed identities independently, without reading
            # observe-only/private content or following symlinked parents.
            for path_text,row in expected.items():
                relative=Path(path_text).relative_to(root)
                if (not relative.parts or relative.parts[0] not in categories
                        or (row['observe_only'] and relative.parts[0] in ('backups','plans'))
                        or row['state']!='managed' or not row['required']):continue
                path=root
                try:
                    for part in relative.parts[:-1]:
                        path=path/part;info=path.lstat()
                        if not stat.S_ISDIR(info.st_mode):
                            raise Conflict('Package artifact parent changed; preserve and inspect it')
                    info=(path/relative.parts[-1]).lstat()
                except (FileNotFoundError,NotADirectoryError):
                    raise Conflict('Required package artifact disappeared; restore it before collection') from None
                expected_kind=(row.get('details',{}).get('physical') or {}).get('kind')
                if expected_kind not in ('file','link','directory'):
                    expected_kind='link' if row['kind']=='link' else 'directory' if row.get('details',{}).get('legacy_tree') else 'file'
                valid={'file':stat.S_ISREG,'link':stat.S_ISLNK,'directory':stat.S_ISDIR}
                if not valid[expected_kind](info.st_mode):
                    raise Conflict('Required package artifact changed type; preserve and inspect it')
        def require_unchanged_registry():
            fresh=self.read()
            actual={r['canonical_path']:r for r in fresh['artifacts'].values() if inside(r['canonical_path'],str(root))}
            if actual!=expected:
                raise Conflict('Package registry changed during collection; retry from a fresh snapshot')
        require_registered_files()
        for category in categories:
            folder = root / category
            if not folder.is_dir() or folder.is_symlink():
                continue
            for path in sorted(folder.rglob('*')):
                if '.git' in path.parts or '__pycache__' in path.parts:
                    continue
                try:st=path.lstat()
                except (FileNotFoundError,NotADirectoryError):
                    raise Conflict('Package file disappeared during collection; retry from settled bytes') from None
                if stat.S_ISLNK(st.st_mode) or stat.S_ISDIR(st.st_mode):continue
                if not stat.S_ISREG(st.st_mode):
                    raise Conflict('Special file in a durable package category; preserve and inspect it')
                if (st.st_dev,st.st_ino) in writers:continue
                existing = expected.get(str(path))
                if existing:
                    # Collection owns generated outputs, not source/runtime/external
                    # references. In particular, private DB preimages may exceed the
                    # managed-file cap and must never be re-read or accepted here.
                    if existing['observe_only']:
                        continue
                    if refresh:
                        observed=self.snapshot(path)
                        if observed is None:
                            raise Conflict('Package file disappeared during collection; retry from settled bytes')
                        if observed['sha256'] != existing['content_hash']:
                            result=self.accept(existing['artifact_id'], existing['revision'], 'explicit handoff evidence refresh',_package_guard=(root,expected))
                            expected[str(path)]=result['artifacts'][0]
                    continue
                result=self.register(str(path), 'exec_plan' if category == 'plans' else 'report' if category == 'deliverables' else category,
                              'backup' if category == 'backups' else 'generated',
                              provenance={'origin': 'settled-package-adoption', 'generator': 'UNKNOWN'},
                              package=package['artifact_id'],_package_guard=(root,expected))
                expected[str(path)]=result['artifacts'][0]
        require_registered_files()
        require_unchanged_registry()

    def package_finish(self, directory, status, operation_id=None):
        if status not in ('complete', 'partial', 'blocked'):
            raise Conflict('finish closes a work package; choose complete/partial/blocked, not a SuperTask state')
        self.collect_package(directory)
        request = {'directory': str(Path(directory).resolve()), 'work_package_status': status}
        def prepare(state, op):
            old = self.package_at(directory, state); row = copy.deepcopy(old)
            row['details']['package']['state'] = status
            row['details']['package']['deliverables'] = sorted(str(p.relative_to(directory)) for p in (Path(directory) / 'deliverables').rglob('*') if p.is_file() and not p.is_symlink())
            row['revision'] += 1; row['updated_at'] = now()
            return {'paths': [row['canonical_path']], 'changes': [{'before': old, 'after': row}], 'physical': [{'kind': 'none'}]}
        result = self.run('package.finish', request, prepare, operation_id)
        row = next(r for r in result['artifacts'] if r['kind'] == 'work_package')
        target = self.root / 'deliverables' / Path(directory).name
        if row['details']['package']['deliverables']:
            target.parent.mkdir(exist_ok=True)
            if target.is_symlink() and target.resolve() == Path(directory) / 'deliverables':
                pass
            elif not target.exists() and not target.is_symlink():
                target.symlink_to(Path(directory) / 'deliverables', target_is_directory=True)
        return self.package_value(row, result)

    def package_continue(self, directory, session='', operation_id=None):
        """A later session takes a package over: it is active again and bound to that session, so what the session
        adds by shell is adopted at the next finish or handoff. Who held it before, and in which state, stays on the
        package. No file is read, moved or changed."""
        request = {'directory': str(Path(directory).resolve()), 'session': session}
        def prepare(state, op):
            old = self.package_at(directory, state); meta = old['details']['package']
            if meta['state'] == 'active' and meta['session'] == session:
                return {'paths': [], 'changes': [], 'physical': [{'kind': 'none'}]}
            row = copy.deepcopy(old); row['revision'] += 1; row['updated_at'] = now()
            row['details']['package'].update(state='active', session=session,
                                             continued={'at': row['updated_at'], 'from_session': meta['session'], 'from_state': meta['state']})
            return {'paths': [row['canonical_path']], 'changes': [{'before': old, 'after': row}], 'physical': [{'kind': 'none'}]}
        result = self.run('package.continue', request, prepare, operation_id)
        row = self.package_at(directory); handoff = Path(row['canonical_path']) / 'HANDOFF.md'
        return {**self.package_value(row, result), 'handoff': str(handoff) if handoff.is_file() else None,
                'next_action': ('Read its HANDOFF.md, then work' if handoff.is_file() else 'Work') + ' in this directory; it is this session\'s work package now. finish or handoff records what you add.'}

    def migrate(self, apply=False):
        legacy = []
        for path in sorted([*(self.root / 'work').glob('*/task.json'), *(self.root / 'work').glob('*/*/task.json')]):
            value = decode(path.read_bytes())
            if value.get('schema') != 'opencode.task/v1':
                raise Conflict('Unknown legacy work package schema at ' + str(path))
            legacy.append((path.parent, value))
        if not apply:
            return {'status': 'REPORT_ONLY', 'work_packages': [str(p) for p, _ in legacy],
                    'note': 'Metadata adoption only. Existing projects/runtime/archives are not moved.'}
        adopted = []
        for directory, value in legacy:
            if self.ledger.exists() and any(r['canonical_path'] == str(directory) for r in self.read()['artifacts'].values()):
                continue
            def prepare(state, op, directory=directory, value=value):
                self.owned(directory)
                meta = {key: value.get(key, default) for key, default in [('slug', directory.name), ('session', ''), ('project', ''), ('state', 'partial'), ('deliverables', []), ('depends_on', [])]}
                row = self.row(str(directory), 'work_package', 'artifact', session_id=meta['session'] or None,
                               provenance={'origin': 'legacy-work-package-adoption', 'generator': 'UNKNOWN'}, details={'package': meta})
                return {'paths': [str(directory)], 'changes': [{'before': None, 'after': row}], 'physical': [{'kind': 'none'}]}
            result = self.run('migrate.package', {'directory': str(directory)}, prepare,
                              'op_migrate_' + hashlib.sha256(str(directory).encode()).hexdigest()[:32])
            adopted.append(result['artifacts'][0]['artifact_id'])
        for directory, value in legacy:
            package=self.package_at(directory)
            project=value.get('project')
            if project and Path(project).exists() and not package['project_id']:
                existing=next((r for r in self.read()['artifacts'].values() if r['canonical_path']==str(Path(project).resolve())),None)
                if not existing:existing=self.register(str(Path(project).resolve()),'project','source')['artifacts'][0]
                def bind(state,op,package=package,existing=existing):
                    old=self.identity(state,package['artifact_id']);row=copy.deepcopy(old);row['project_id']=existing['artifact_id'];row['revision']+=1;row['updated_at']=now()
                    return {'paths':[row['canonical_path']],'changes':[{'before':old,'after':row}],'physical':[{'kind':'none'}]}
                self.run('migrate.project-binding',{'package':package['artifact_id'],'project':existing['artifact_id']},bind)
            dependencies=[self.package_at(p)['artifact_id'] for p in value.get('depends_on',[])]
            package=self.package_at(directory)
            if package['inputs']!=dependencies:self.relate(package['artifact_id'],package['revision'],dependencies)
            self.collect_package(directory)
            manifest=directory/'handoff.json'
            if manifest.exists() and not any(r['canonical_path']==str(manifest) for r in self.read()['artifacts'].values()):
                from handoff import publish
                old=decode(manifest.read_bytes())
                keys={'objective','completed','next_actions','constraints','decisions','checks','depends_on','memory_refs','execution_refs'}
                publish(self.root,directory,{k:v for k,v in old.items() if k in keys})
        # Historical relocations are imported as receipts, never rewritten into invented past events.
        archive=self.root/'archive'
        for folder in ('records','backups','deliverables'):
            for path in sorted((archive/folder).iterdir()) if (archive/folder).exists() else []:
                if path.is_symlink():continue
                if any(r['canonical_path']==str(path) for r in self.read()['artifacts'].values()):continue
                details={};category='archive';provenance={'origin':'historical-archive-adoption','generator':'UNKNOWN'}
                if path.is_dir():
                    from files import fingerprint
                    try:details['legacy_tree']=fingerprint(path,tree=True)['tree_sha256']
                    except PermissionError:
                        category='external';provenance['content_verification']='NOT_PROVEN_UNREADABLE_CONTENT';provenance['ownership']='original owner; reference only'
                self.register(str(path),'legacy-report' if path.is_dir() else 'historical-archive',category,
                              provenance=provenance,**details)
        for path in sorted(archive.glob('*.json')):
            if path.is_file() and not path.is_symlink() and not any(r['canonical_path']==str(path) for r in self.read()['artifacts'].values()):
                self.register(str(path),'historical-receipt','archive',provenance={'origin':'historical-receipt-adoption','generator':'UNKNOWN'})
        return {'status': 'MIGRATED', 'adopted': adopted, 'physical_moves': 0}

    def native_prepare(self, targets, expected_hashes, operation_id, correlation):
        request = {'targets': targets, 'expected_hashes': expected_hashes, 'correlation': correlation}
        def prepare(state, op):
            changes, physical = [], []
            for text in targets:
                path = self.owned(text)
                held = [key for key, plan in state['pending'].items() if any(
                    path.is_relative_to(p) or Path(p).is_relative_to(path) for p in plan.get('paths', []))]
                if held:
                    raise Conflict(f"ARTIFACT_BUSY: operation {', '.join(held[:3])} owns this path and did not finish; "
                                   'this write did not start. Run opencode-files reconcile --apply, then retry; do not copy it under a new name',
                                   {'path': str(path), 'owner_operation_ids': held, 'native_leaf_started': False})
                if path.is_symlink():
                    raise Conflict('Native mutation through a managed symlink is denied; inspect the registered target')
                if path.name in ('task.json', 'handoff.json', 'HANDOFF.md', 'AGENTS.md', 'CLAUDE.md'):
                    raise Conflict('Generated workspace view: use handoff/finish/reconcile, not direct file mutation')
                if path.relative_to(self.root).parts[0] != 'work':
                    raise Conflict('Archive/quarantine objects change only through their lifecycle operation')
                old = next((r for r in state['artifacts'].values() if r['canonical_path'] == str(path)), None)
                observed = self.snapshot(path)
                if old and (not observed or observed['sha256']!=old['content_hash']):
                    raise self.drift_conflict(old, observed, 'write refused, nothing written', native_leaf_started=False, replay_allowed=False)
                if old and (old['state'] != 'managed' or old['observe_only']):
                    raise Conflict('Artifact is not mutable in this lifecycle/class; inspect before continuing')
                package = next((p for p in state['artifacts'].values() if p['kind'] == 'work_package' and str(path).startswith(p['canonical_path'] + '/')), None)
                category='backup' if package and path.relative_to(package['canonical_path']).parts[0]=='backups' else 'generated'
                row = copy.deepcopy(old) if old else self.row(str(path), 'native-output', category)
                if old:
                    row['revision'] += 1; row['updated_at'] = now()
                row['content_hash'] = expected_hashes.get(str(path))
                row['session_id'] = correlation.get('session_id'); row['producer'] = correlation.get('agent', 'Native')
                row['provenance'] = {'origin': 'native-leaf', 'generator': row['producer'], 'tool_call_id': correlation.get('tool_call_id')}
                package = next((p for p in state['artifacts'].values() if p['kind'] == 'work_package' and str(path).startswith(p['canonical_path'] + '/')), None)
                row['work_package_id'] = package['artifact_id'] if package else None
                changes.append({'before': old, 'after': row})
                physical.append({'kind': 'native', 'to': str(path), 'before': self.snapshot(path), 'expected_hash': expected_hashes.get(str(path))})
            return {'paths': targets, 'changes': changes, 'physical': physical}
        return self.run('native.write', request, prepare, operation_id, native=True)

    def native_finish(self, operation_id, succeeded):
        with self.locked():
            state = self.state
            if operation_id in state['operations']:
                return state['operations'][operation_id]
            if operation_id not in state['pending']:
                raise Conflict('No durable native intent for this operation ID')
            plan = state['pending'][operation_id]
            if succeeded:
                return self.commit(operation_id, plan, native=True)
            return self.recover_one(state, operation_id)

    def history(self, artifact_id=None, session=None, operation_id=None):
        events, _ = self.read_events()
        found = []
        for event in events:
            if session and event['actor'].get('session_id') != session:
                continue
            if operation_id and event['operation_id'] != operation_id:
                continue
            if artifact_id and artifact_id not in [c['after']['artifact_id'] for c in event['data'].get('changes', [])]:
                continue
            found.append(event)
        return {'schema': 'opencode.operation-history/v1', 'authority': 'committed/prepared workspace mutation history, not runtime Trace', 'events': found}

    def unregistered_lifecycle(self, state, seconds=None, wanted=None):
        """What archive/ and quarantine/ hold beside the registered objects: (files, folders with their counts, unreadable folders).

        A file beside registered objects is named by itself. A folder in which nothing is registered, at any depth, is
        one thing to the ledger: it is named once, with the number of files in it. The archive's own namespaces are never
        such a folder, only what lies in them. A folder that a registered legacy report covers is that report and is not
        entered. Names are listed, no file is opened and no link below the two folders is followed. Counting stops after
        `seconds` over all folders together, and at once for a folder that is not `wanted`; a folder that was not counted
        to the end is always reported, so none leaves the report because counting took too long."""
        from files import CATEGORIES
        known = {r['canonical_path'] for r in state['artifacts'].values()}
        covered = {r['canonical_path'] for r in state['artifacts'].values() if r['kind'] == 'legacy-report'}
        tops = [self.root / name for name in ('archive', 'quarantine')]
        below = tuple(str(top) + os.sep for top in tops)
        leads = {str(parent) for path in known if path.startswith(below) for parent in Path(path).parents}
        leads |= {str(self.root / 'archive' / name) for name in ('managed', *CATEGORIES)}
        deadline = None if seconds is None else time.monotonic() + seconds
        files, folders, unreadable = [], [], []
        pending = [str(top) for top in tops if top.is_dir() and not any(top.is_relative_to(path) for path in covered)]
        while pending:
            here = pending.pop()
            try:
                with os.scandir(here) as listing:
                    entries = [(entry.path, entry.is_dir(follow_symlinks=False)) for entry in listing]
            except (FileNotFoundError, NotADirectoryError):
                continue  # moved away since it was listed
            except OSError:
                unreadable.append(here); continue
            for path, directory in entries:
                if not directory:
                    if path not in known:
                        files.append(path)
                elif path in covered:
                    continue
                elif path in leads:
                    pending.append(path)
                else:
                    count = self.count_tree(path, deadline if wanted is None or wanted(path) else time.monotonic())
                    closed = count.pop('unreadable')
                    if count['files'] or count['counted'] != 'all':
                        folders.append((path, {**count, 'unreadable_folders': len(closed)}))
                    else:
                        unreadable += closed
        return sorted(files), sorted(folders, key=lambda item: item[0]), sorted(unreadable)

    @staticmethod
    def count_tree(top, deadline=None):
        """Files (links included) and folders below one folder, the folders that cannot be listed, and whether all were
        counted. The first file may take longer than the rest: it says whether the folder holds anything at all."""
        files = folders = seen = 0; unreadable = []; pending = [top]; cut = False
        def late():
            return deadline is not None and time.monotonic() > (deadline if files else deadline + COUNT_SECONDS)
        while pending and not cut:
            if late():
                break
            here = pending.pop()
            try:
                with os.scandir(here) as listing:
                    for entry in listing:
                        if entry.is_dir(follow_symlinks=False):
                            folders += 1; pending.append(entry.path)
                        else:
                            files += 1
                        seen += 1
                        if not seen & 4095 and late():
                            cut = True; break
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError:
                unreadable.append(here)
        return {'files': files, 'folders': folders, 'unreadable': unreadable, 'counted': 'at least' if pending or cut else 'all'}

    @staticmethod
    def durable_files(folder):
        """The regular files below a package folder that a handoff would index (no links, nothing of .git or __pycache__),
        and the folders that cannot be listed or entered. What goes away meanwhile is not there."""
        files, unreadable = [], set()
        def denied(error):
            if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                unreadable.add(error.filename)
        for here, folders, names in os.walk(folder, onerror=denied):
            folders[:] = [name for name in folders if name not in ('.git', '__pycache__')]
            for path in (os.path.join(here, name) for name in names if name not in ('.git', '__pycache__')):
                try:
                    if stat.S_ISREG(os.lstat(path).st_mode):
                        files.append(path)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    unreadable.add(here)
        return sorted(files), sorted(unreadable)

    def examine(self, count_seconds=COUNT_SECONDS, wanted=None):
        """Every finding, one by one, and the work packages they can belong to. What cannot be examined is a finding."""
        issues, info, checks, warnings = [], [], [], []
        def issue(code, message, action, **extra):
            issues.append({'severity': 'critical', 'code': code, 'message': message, 'next_action': action, **extra})
        def warn(code, message, action, **extra):
            warnings.append({'severity': 'warning', 'code': code, 'message': message, 'next_action': action, **extra})
        try:
            if self.ledger.exists() and not self.ledger.is_file():
                raise Conflict('Ledger is not a regular file')
            events, fragments = self.read_events(allow_fragments=True)
            if fragments:
                issue('LEDGER_FRAGMENT', 'Incomplete ledger tail is retained', 'Run reconcile --apply; exact fragment bytes will be acknowledged, never rewritten')
            state = self.fold(events)
            checks += ['ledger', 'identity', 'lifecycle', 'relationships', 'schema', 'runtime isolation']
        except (ValueError, OSError, UnicodeDecodeError) as error:
            issue('LEDGER_INVALID', str(error), 'Preserve history; inspect its reported byte/sequence conflict before recovery')
            return {'status': 'FAIL', 'critical': len(issues), 'warning': 0, 'issues': issues, 'checks': checks, 'info': info}, set()
        if not state['workspace']:
            issue('NOT_INITIALIZED', 'No workspace registry/ledger has been adopted', 'Run migrate --apply before managed mutation')
        try:
            cached = decode(regular_bytes(self.registry)); validate(cached, SCHEMA['$defs']['registry'])
            self.invariants(cached)
            # A native write in progress is in the Ledger alone until it is finished: then what a reader makes of both has to be the state.
            late = events[cached['source']['sequence']:]
            if cached != state and not (late and all(event['phase'] == 'PREPARE' for event in late) and self.resume() and self.state == state):
                issue('REGISTRY_STALE', 'Registry differs from committed Ledger facts', 'Run reconcile --apply to preserve the old view and rebuild it')
        except (ValueError, OSError, RuntimeError, AttributeError, KeyError, TypeError) as error:
            issue('REGISTRY_INVALID', str(error), 'Run reconcile --apply to rebuild this derived view from valid Ledger facts')
        by_path = {r['canonical_path']: r for r in state['artifacts'].values()}
        packages = {path for path, r in by_path.items() if r['kind'] == 'work_package'}
        prepared = {e['operation_id']: e['timestamp'] for e in events if e['phase'] == 'PREPARE'}
        for op, plan in state['pending'].items():
            issue('PENDING_OPERATION', 'A durable operation has no terminal receipt', 'Run reconcile; review conflicts before dependent mutation', operation_id=op,
                  operation=plan['action'], paths=plan['paths'], since=prepared[op], session_id=plan['actor'].get('session_id'))
        for row in state['artifacts'].values():
            if row['observe_only'] and not row['required']:
                info.append({'code':'RETIRED_REFERENCE','artifact_id':row['artifact_id'],'path':row['canonical_path']})
                continue
            try:
                found = self.snapshot(row['canonical_path'], row['observe_only'])
                if found is None and row['required']:
                    issue('MISSING_ARTIFACT', row['canonical_path'], 'Restore from its original owner/checkpoint or review a lifecycle change', artifact_id=row['artifact_id'])
                elif found and not row['observe_only'] and found['sha256'] != row['content_hash']:
                    command = self.drift_recovery(row, found)
                    issue('HASH_MISMATCH', row['canonical_path'], 'Preserve changed bytes; inspect Trace/checkpoints, then restore the version'+
                          (f' or, if the current bytes are intended, record them as intended by running exactly: {command}' if command else ' through its owner; opencode-files accept does not apply to it'),
                          artifact_id=row['artifact_id'], expected_sha256=row['content_hash'], observed_sha256=found['sha256'], **({'recovery_command': command} if command else {}))
                if found and not row['observe_only'] and found['kind']=='directory' and row['details'].get('legacy_tree'):
                    from files import fingerprint
                    if fingerprint(Path(row['canonical_path']),tree=True)['tree_sha256']!=row['details']['legacy_tree']:
                        issue('ARCHIVE_TREE_DRIFT',row['canonical_path'],'Preserve changed bytes; review original relocation receipt',artifact_id=row['artifact_id'])
                if found and found['kind'] == 'link' and not Path(row['canonical_path']).exists():
                    issue('BROKEN_SYMLINK', row['canonical_path'], 'Inspect the registered target; restore it or quarantine the link', artifact_id=row['artifact_id'])
                if row['observe_only']:
                    info.append({'code': 'OBSERVE_ONLY', 'artifact_id': row['artifact_id'], 'path': row['canonical_path']})
                if row['provenance'].get('generator') == 'UNKNOWN':
                    info.append({'code': 'HISTORICAL_GENERATOR_UNKNOWN', 'artifact_id': row['artifact_id']})
            except (ValueError, OSError) as error:
                issue('PATH_INVALID', str(error), 'Inspect the symlink/path ownership boundary', artifact_id=row['artifact_id'], path=row['canonical_path'])
        expected_graph = self.graph(state)
        try:
            if facts(decode(regular_bytes(self.root / 'graph.json'))) != facts(expected_graph):
                issue('GRAPH_STALE', 'DAG/index is a modified or stale projection', 'Run graph rebuild or reconcile --apply; never edit graph state')
        except (ValueError, OSError, RuntimeError):
            issue('GRAPH_MISSING', 'Derived artifact graph is missing/invalid', 'Run graph rebuild or reconcile --apply')
        def examine_package(package):
            directory = Path(package['canonical_path'])
            try:
                value = decode(regular_bytes(directory / 'task.json'))
                if facts(value) != self.package_facts(package):
                    issue('PACKAGE_VIEW_STALE', str(directory), 'Run reconcile --apply to rebuild the compatibility view')
            except (ValueError, OSError, RuntimeError):
                issue('PACKAGE_VIEW_MISSING', str(directory), 'Run reconcile --apply')
            if 'handoff_snapshot' in by_path.get(str(directory/'handoff.json'),{'details':{}})['details']:
                from handoff import inspect
                # The facts this check replayed, not a fresh replay of the whole ledger for every package.
                try:freshness=inspect(self.root,directory,self,state)
                except (ValueError,OSError,RuntimeError) as error:freshness={'status':'NOT_PROVEN_STALE','issues':[{'path':str(directory),'reason':'handoff could not be inspected: '+str(error)}]}
                if freshness['status']!='PASS_FRESH':
                    issue('HANDOFF_STALE',str(directory/'HANDOFF.md'),'Inspect then explicitly republish changed evidence; reconcile never fabricates current prose',issues=freshness['issues'])
            try:planned=package['details']['package']['state']=='complete' and any((directory/'plans/active').glob('*.md'))
            except OSError:planned=False  # the folder is named below as one that cannot be listed
            if planned:
                issue('COMPLETED_PACKAGE_ACTIVE_PLAN',str(directory/'plans/active'),'Move the accepted ExecPlan to plans/completed using its artifact ID; retain debt explicitly')
            # An active package's own shell writes are adopted when it is finished or handed off; until then they are
            # pending, not drift. A closed package with unknown files is drift.
            active = package['details']['package']['state'] == 'active'
            for category in ('ops', 'logs', 'evidence', 'backups', 'deliverables', 'plans'):
                folder = directory / category
                if not folder.is_dir() or folder.is_symlink():
                    continue
                files, unreadable = self.durable_files(folder)
                for path in unreadable:
                    warn('UNREADABLE_FOLDER', path, 'This folder cannot be listed, so what it holds is not checked; inspect it as its owner')
                for path in files:
                    if path not in by_path:
                        if active:
                            warn('PENDING_COLLECTION', path, 'Adopted when this package is finished or handed off')
                        else:
                            issue('UNREGISTERED_DURABLE_FILE', path, 'Register settled bytes with provenance or close/collect this work package; do not assume ownership of unknown files')
        for package in (r for r in state['artifacts'].values() if r['kind'] == 'work_package'):
            try:
                examine_package(package)
            except (ValueError, OSError, RuntimeError) as error:
                issue('PATH_INVALID', str(error), 'Inspect the symlink/path ownership boundary', artifact_id=package['artifact_id'], path=package['canonical_path'])
        homes = {Path(p).relative_to(self.root / 'work').parts[:1] for p in packages if Path(p).is_relative_to(self.root / 'work')}
        try:
            entries = sorted((self.root/'work').iterdir()) if (self.root/'work').exists() else []
        except OSError as error:
            entries = []; issue('PATH_INVALID', str(error), 'Inspect the symlink/path ownership boundary', path=str(self.root/'work'))
        for path in entries:
            if (path.name,) not in homes:
                issue('UNKNOWN_WORK_ENTRY',str(path),'Inspect ownership; keep legitimate work in a work package (opencode-files new) or explicitly quarantine after review. An existing folder cannot be registered as a work package')
        files, folders, unreadable = self.unregistered_lifecycle(state, count_seconds, wanted)
        for path in files:
            issue('UNREGISTERED_LIFECYCLE_FILE',path,'Preserve it; inspect provenance and explicitly register/quarantine, never auto-adopt')
        for path, count in folders:
            issue('UNREGISTERED_LIFECYCLE_TREE',path,'Preserve it; inspect provenance and explicitly register/quarantine, never auto-adopt. Nothing in this folder is registered: '
                  'one that stays as it is can be registered as one observe-only reference (register PATH --kind legacy-report --class external)',**count)
        for path in unreadable:
            warn('UNREADABLE_FOLDER',path,'This folder cannot be listed, so what it holds is not checked; inspect it as its owner')
        checks += ['registry', 'filesystem parity', 'provenance shape', 'archive isolation', 'symlinks', 'DAG projection', 'derived views']
        return {'status': 'PASS' if not issues else 'FAIL', 'critical': len(issues), 'warning': len(warnings), 'issues': issues + warnings,
                'checks': checks, 'info': info, 'artifacts': len(state['artifacts']),
                'task_authority': 'SuperTask; package status is not execution task state'}, packages

    def ledger_stamp(self):
        try:
            st = self.ledger.stat()
        except OSError:
            return None
        return st.st_ino, st.st_size, st.st_mtime_ns

    def wait_for_writer(self, seconds):
        """Let a running operation finish; False when one is still running. The shared lock is given back at once and
        nothing is written."""
        try:
            fd = os.open(self.store / 'lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return True
        try:
            deadline = time.monotonic() + seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB); return True
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        return False
                    time.sleep(0.05)
        except OSError:
            return True
        finally:
            os.close(fd)

    def doctor(self, brief=False, codes=None, under=None, count_seconds=COUNT_SECONDS):
        """Read-only integrity check. status, critical, warning, `codes` and `info_codes` are always totals over every finding.

        `issues` holds every finding one by one; `codes` (a list of codes) and `under` (a path) narrow what is listed,
        and `brief` folds it: see brief(). An operation that runs while this checks would look like drift (its views are
        not rebuilt yet, or the object was moved since), so the check then runs once more and says if that did not help
        either."""
        top = Path(os.path.abspath(under)) if under else None
        def listed(finding):
            return (not codes or finding['code'] in codes) and (top is None or any(Path(path).is_relative_to(top) for path in finding_paths(finding)))
        for _ in range(2):
            alone = self.wait_for_writer(WRITER_SECONDS); before = self.ledger_stamp()
            report, packages = self.examine(count_seconds, lambda path: listed({'code': 'UNREGISTERED_LIFECYCLE_TREE', 'message': path}))
            if alone and self.ledger_stamp() == before:
                break
        else:
            report['issues'].append({'severity': 'warning', 'code': 'CHANGED_DURING_CHECK', 'message': 'Other operations were running while this was checked',
                                     'next_action': 'Findings about what they changed may already be settled; run doctor again when they are done'})
            report['warning'] += 1
        def totals(entries):
            out = {}
            for entry in entries:
                out[entry['code']] = out.get(entry['code'], 0) + 1
            return out
        report = {**{key: report[key] for key in ('status', 'critical', 'warning')}, 'codes': totals(report['issues']), **report, 'info_codes': totals(report['info'])}
        if codes or under:
            report['issues'] = [f for f in report['issues'] if listed(f)]; report['info'] = [f for f in report['info'] if listed(f)]
            report['listed'] = {'codes': sorted(codes or []), 'under': str(top) if top else None, 'findings': len(report['issues']), 'info': len(report['info'])}
        return self.brief(report, packages) if brief else report

    def brief(self, report, packages):
        """The same totals with the findings folded for reading: few findings of a code stay as they are; more are one
        entry for each place (the work package they are in), with their number, some paths and the command that lists
        them; places beyond the limit are one last entry. Nothing is left out of a number."""
        homes = {}
        def place(finding):
            path = next(iter(finding_paths(finding)), None)
            if path is None:
                return None
            folder = os.path.dirname(path)
            if folder not in homes:
                here = Path(folder)
                home = next((str(parent) for parent in (here, *here.parents) if str(parent) in packages), None)
                if home is None:
                    parts = here.relative_to(self.root).parts if here.is_relative_to(self.root) else ()
                    home = str(self.root.joinpath(*parts[:2])) if len(parts) >= 2 else folder
                homes[folder] = home
            return homes[folder]
        def single(finding):
            out = {}
            for key, value in finding.items():
                out[key] = value
                if isinstance(value, list) and len(value) > BRIEF_PATHS:
                    out[key] = value[:BRIEF_PATHS]; out[key + '_total'] = len(value)
            return out
        def folded(found, message, examples, listing, where=None, **extra):
            actions = {f['next_action'] for f in found}
            out = {'severity': found[0]['severity'], 'code': found[0]['code'], 'message': message, 'count': len(found), **extra}
            if 'files' in found[0]:
                out.update(files=sum(f['files'] for f in found), unreadable_folders=sum(f['unreadable_folders'] for f in found),
                           counted='all' if all(f['counted'] == 'all' for f in found) else 'at least')
            out.update(examples=examples, next_action=actions.pop() if len(actions) == 1 else 'Each finding names its own next action; list them',
                       list='opencode-files doctor --json --code ' + found[0]['code'] + (' --under ' + shlex.quote(where) if where else ''))
            # A place inside another is listed with it, and the last entry's command lists the whole code: say the number.
            if listing != len(found):
                out['list_count'] = listing
            return out
        issues, groups = [], {}
        for finding in report['issues']:
            groups.setdefault((finding['severity'], finding['code']), []).append(finding)
        for (severity, code), found in groups.items():
            limit = BRIEF_PLACES[severity]
            if len(found) <= limit:
                issues += [single(f) for f in found]; continue
            places = {}
            for finding in found:
                places.setdefault(place(finding), []).append(finding)
            order = sorted(places, key=lambda where: (-len(places[where]), where or ''))
            named, rest = (order, []) if len(order) <= limit else (order[:limit - 1], order[limit - 1:])
            for where in named:
                group = places[where]
                if len(group) == 1:
                    issues.append(single(group[0]))
                elif where is None:
                    issues.append(folded(group, group[0]['message'], [f.get('operation_id') or f.get('artifact_id') or f['message'] for f in group[:BRIEF_PATHS]], len(found)))
                else:
                    inside = sum(len(places[other]) for other in places if other is not None and (other == where or other.startswith(where.rstrip('/') + '/')))
                    issues.append(folded(group, where, [os.path.relpath(finding_paths(f)[0], where) for f in group[:BRIEF_PATHS]], inside, where))
            if rest:
                more = [finding for where in rest for finding in places[where]]
                issues.append(folded(more, str(len(rest)) + ' more places', [where for where in rest if where][:BRIEF_PATHS], len(found), places=len(rest)))
        return {**report, 'issues': issues, 'info': [{'code': code, 'count': count} for code, count in report['info_codes'].items()],
                'list_all': 'opencode-files doctor --json --details'}

    def reconcile(self, apply=False, brief=False):
        # Also before applying: a workspace that cannot be checked is refused here, with nothing changed.
        report = self.doctor(brief, count_seconds=0 if apply else COUNT_SECONDS)
        if not apply:
            return {'status': 'REPORT_ONLY', 'doctor': report}
        conflicts, recovered = [], []
        with self.locked():
            self.replay(allow_fragments=True)  # a repair starts from the whole Ledger, whatever the seal says
            if self.fragments:
                # Append a delimiter if needed; retain every original byte, then acknowledge exact fragments.
                raw = self.ledger.read_bytes()
                if raw and not raw.endswith(b'\n'):
                    with self.ledger.open('ab') as stream:
                        stream.write(b'\n'); stream.flush(); os.fsync(stream.fileno())
                self.replay(allow_fragments=True)
                self.append('REPAIR', 'ledger.acknowledge-tail', 'op_repair_' + secrets.token_hex(16), {'fragments': self.fragments})
                self.fragments = []
            if not self.state['workspace']:
                self.append('INIT','initialize','op_init_'+secrets.token_hex(16),{'workspace':{'id':'ws_'+secrets.token_hex(16),'root':str(self.root)}})
            for op in list(self.state['pending']):
                try:
                    recovered.append(self.recover_one(self.state, op))
                except (ValueError, OSError) as error:
                    conflicts.append({'operation_id': op, 'reason': str(error), 'action': 'preserve objects; inspect original Trace/checkpoint evidence'})
            # Keep corrupt/stale derived bytes as forensic data before replacing a projection.
            for path in (self.registry, self.root / 'graph.json'):
                if path.exists():
                    raw = path.read_bytes(); target = self.store / 'forensics' / (path.name + '.' + hashlib.sha256(raw).hexdigest())
                    if not target.exists():
                        target.parent.mkdir(exist_ok=True, mode=0o700)
                        with target.open('xb') as stream:
                            os.chmod(target, 0o600); stream.write(raw); stream.flush(); os.fsync(stream.fileno())
            self.append('NOTE', 'reconcile.projections', 'op_reconcile_' + secrets.token_hex(16), {'conflicts': conflicts})
            self.behind = None; self.project()
        return {'status': 'RECONCILED' if not conflicts else 'CONFLICT', 'recovered': recovered, 'conflicts': conflicts, 'doctor': self.doctor(brief)}

    def gc(self, apply=False, age_days=7):
        """Ephemeral policy only. No archive/backup/tombstone deletion and no running-package cleanup."""
        state = self.read(); cutoff = time.time() - age_days * 86400; candidates, held = [], []
        for package in (r for r in state['artifacts'].values() if r['kind'] == 'work_package'):
            if package['details']['package']['state'] != 'complete':
                held.append({'package': package['artifact_id'], 'reason': 'open work package'}); continue
            for folder_name in ('tmp', 'build'):
                folder = Path(package['canonical_path']) / folder_name
                if not folder.is_dir() or folder.is_symlink():
                    continue
                for path in folder.rglob('*'):
                    if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                        candidates.append({'path': str(path), 'action': 'report-only; explicit artifact quarantine required', 'class': 'scratch' if folder_name == 'tmp' else 'generated'})
        if apply:
            raise Conflict('GC is conservative report-only; inspect candidates and use explicit register/quarantine operations. No automatic deletion.')
        return {'status': 'DRY_RUN', 'retention_days': age_days, 'candidates': candidates, 'held': held,
                'archive_backup_tombstone_policy': 'retained; no deletion without a separately verified ownership/reference proof'}

    def bundle(self, action, outputs, updates=None, operation_id=None, specs=None, expected_revisions=None):
        """One durable operation for related generated outputs and relationship metadata."""
        request={'outputs':{str(p):hashlib.sha256(data).hexdigest() for p,data in outputs.items()},'updates':updates or {},'specs':specs or {}}
        if expected_revisions is not None:request['expected_revisions']=expected_revisions
        stage = _PrepareStage(self.store)
        def prepare(state,op):
            for key,revision in (expected_revisions or {}).items():self.identity(state,key,revision)
            changes,physical,paths=[],[],[]
            stage_path=stage.create(op)
            for index,(path,data) in enumerate(outputs.items()):
                path=self.owned(path);old=next((r for r in state['artifacts'].values() if r['canonical_path']==str(path)),None)
                if old and (old['observe_only'] or old['state']!='managed'):
                    raise Conflict('Generated output is not writable in its current class/lifecycle')
                row=copy.deepcopy(old) if old else self.row(str(path),'handoff-view','generated',provenance={'origin':'derived-handoff','generator':'controller'})
                if old:row['revision']+=1;row['updated_at']=now()
                row['content_hash']=hashlib.sha256(data).hexdigest();row['details']['derived_action']=action
                if not old and path.is_relative_to(self.root/'archive'):row['state']='archived'
                spec=(specs or {}).get(str(path),{})
                for key in ('kind','class','work_package_id'):
                    if key in spec:row[key]=spec[key]
                row['details'].update(spec.get('details',{}))
                payload=stage_path/str(index)
                with payload.open('xb') as stream:
                    os.chmod(payload,0o600);stream.write(data);stream.flush();os.fsync(stream.fileno())
                prior=self.snapshot(path)
                if old and prior and prior['sha256']!=old['content_hash']:
                    raise Conflict('Existing generated output drifted; preserve it and reconcile before publication')
                physical.append({'kind':'replace' if prior else 'publish','from':str(payload),'to':str(path),'snapshot':self.snapshot(payload,True),'before':prior})
                changes.append({'before':old,'after':row});paths.append(str(path))
            output_ids={c['after']['canonical_path']:c['after']['artifact_id'] for c in changes}
            for change in changes:
                spec=(specs or {}).get(change['after']['canonical_path'],{})
                change['after']['inputs']=[output_ids[p] for p in spec.get('inputs_by_path',[])]
            for key,fields in (updates or {}).items():
                old=self.identity(state,key);row=copy.deepcopy(old);row.update(fields);row['revision']+=1;row['updated_at']=now()
                changes.append({'before':old,'after':row});paths.append(row['canonical_path'])
            sync_dir(stage_path)
            return {'paths':paths,'changes':changes,'physical':physical}
        return self.run(action,request,prepare,operation_id,_abort_prepare=stage.abort)

    def legacy_transfer(self, record, forward, operation_id=None):
        """Narrow compatibility adapter; never trusts receipt paths as arbitrary mutation authority."""
        if record.get('schema') != 'opencode.relocation/v1' or record.get('home') != str(self.root.parent):
            raise Conflict('Legacy receipt does not belong to this workspace')
        pairs = record.get('moves', [])
        if not isinstance(pairs, list) or len(pairs) > 256:
            raise Conflict('Invalid or oversized legacy transfer plan')
        for item in pairs:
            original = Path(os.path.abspath(item['from'])); archived = Path(os.path.abspath(item['to']))
            if original.parent != self.root.parent or not re.match(r'^(?:architecture-|deepresearch-|ucla-fds-|input-method-|opencode-|tencent-memory-|kingdom-)', original.name):
                raise Conflict('Legacy original path is not an eligible top-level operation artifact')
            if archived.parent.parent != self.root / 'archive' or archived.parent.name not in ('records', 'backups', 'deliverables') or archived.name != original.name:
                raise Conflict('Legacy archive path is outside the exact classified namespace; nothing was moved')
            source = original if forward else archived
            if source.is_symlink():
                raise Conflict('Legacy symlink transfers require explicit registered link handling')
            # This legacy path was used for historical report folders. Never import code, DBs or runtime roots.
            if source.is_file() and source.suffix.lower() not in ('.md', '.txt', '.png', '.pdf'):
                raise Conflict('Legacy adapter accepts report/media files only; register other artifacts explicitly')
            from files import artifact_directory, fingerprint
            if not artifact_directory(source) or fingerprint(source, tree='tree_sha256' in item['identity']) != item['identity']:
                raise Conflict('Legacy object changed or contains code/runtime/recent content')
        request = {'record': record, 'forward': forward}
        def prepare(state, op):
            changes, physical, paths = [], [], []
            for item in pairs:
                original, archived = Path(item['from']), Path(item['to'])
                source, target = (original, archived) if forward else (archived, original)
                if self.snapshot(target) is not None:
                    raise Conflict('Legacy destination conflict; preserve the occupant')
                old = next((r for r in state['artifacts'].values() if r['canonical_path'] == str(source)), None)
                row = copy.deepcopy(old) if old else self.row(str(target), 'legacy-report', 'archive' if forward else 'external')
                row['canonical_path'] = str(target); row['state'] = 'archived' if forward else 'managed'
                row['observe_only'] = not forward; row['class'] = 'archive' if forward else 'external'
                row['content_hash'] = self.snapshot(source, True)['sha256']; row['revision'] += 1 if old else 0; row['updated_at'] = now()
                row['details']['legacy_tree']=item['identity'].get('tree_sha256')
                row['provenance'] = {'origin': 'validated-legacy-transfer', 'generator': 'UNKNOWN', 'original_path': str(original)}
                changes.append({'before': old, 'after': row}); paths += [str(source), str(target)]
                physical.append({'kind': 'legacy-import' if forward else 'legacy-restore', 'from': str(source), 'to': str(target), 'snapshot': self.snapshot(source, True)})
            return {'paths': paths, 'changes': changes, 'physical': physical}
        return self.run('legacy.import' if forward else 'legacy.restore', request, prepare, operation_id)
