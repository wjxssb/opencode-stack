#!/usr/bin/python3
"""Bind the existing visual sandbox to its admitted Native owner and location."""
import base64
import argparse
import contextvars
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import urllib.parse
import urllib.request

SCOPE = contextvars.ContextVar('sandbox_native_scope')
LOCK = threading.RLock()


def private_json(path, limit=4 << 20):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError('PRIVATE_CANONICAL_FILE_REQUIRED')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077 or metadata.st_nlink != 1 or metadata.st_size > limit:
            raise ValueError('PRIVATE_OWNED_FILE_REQUIRED')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('PRIVATE_FILE_BUDGET')
        return json.loads(raw)
    finally:
        os.close(fd)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_private(path, value):
    path = Path(path)
    temporary = path.with_name('.sandbox-' + os.urandom(12).hex())
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def owner_key(value):
    process, database = value['process'], value['database']
    return {'schema': value['schema'], 'owner_id': value['owner_id'], 'epoch': value['epoch'],
            'process': {key: process[key] for key in ('host', 'boot_id', 'pid', 'proc_start', 'executable')},
            'database': {key: database[key] for key in ('kind', 'path', 'dev', 'ino', 'instance_id')},
            'owner_evidence_epoch': value.get('owner_evidence_epoch')}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ValueError('NATIVE_REDIRECT_REFUSED')


class Binding:
    def __init__(self, path, manage_custody=True):
        self.path = str(Path(path).resolve(strict=True))
        self.value = private_json(path)
        self.sha256 = digest(path)
        if self.value.get('schema') != 'opencode.ssh.visual-sandbox-owner/v1':
            raise ValueError('SANDBOX_OWNER_BINDING_REQUIRED')
        self.directory = self.value['directory']
        if not isinstance(self.directory, str) or not self.directory.startswith('/') or os.path.normpath(self.directory) != self.directory or re.search(r'[\x00-\x1f\x7f]', self.directory):
            raise ValueError('NATIVE_DIRECTORY_REQUIRED')
        self.owner = owner_key(self.value['owner'])
        self.root = Path(self.value['privateRoot'])
        if self.root.resolve(strict=True) != self.root or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise ValueError('PRIVATE_SANDBOX_ROOT_REQUIRED')
        self.custody = Path(self.value['custodyFile'])
        if self.custody.parent != self.root or self.custody.is_symlink():
            raise ValueError('OWNED_SANDBOX_CUSTODY_REQUIRED')
        self.records = {}
        if manage_custody and self.custody.exists():
            previous = private_json(self.custody)
            # An interrupted previous backend is reconciled by its coordinator.
            # No backend restart silently settles or resurrects its processes.
            if any(row.get('state') != 'CLOSED' for row in previous.get('boxes', [])):
                raise ValueError('SANDBOX_PREVIOUS_LIFETIME_UNRESOLVED')
            if previous.get('schema') != 'opencode.ssh.visual-sandbox-custody/v1' or previous.get('ownerID') != self.owner['owner_id'] or previous.get('directory') != self.directory:
                raise ValueError('SANDBOX_PREVIOUS_CUSTODY_SCOPE_CHANGED')
            self.records = {row['id']: {**row, 'ownerID': row.get('ownerID', previous['ownerID']),
                           'ownerEpoch': row.get('ownerEpoch', previous['ownerEpoch']),
                           'directory': row.get('directory', previous['directory'])} for row in previous['boxes']}
        if manage_custody:
            self.flush()

    def api(self, method, route, payload=None, absent=False):
        if digest(self.path) != self.sha256:
            raise ValueError('SANDBOX_BINDING_CHANGED')
        registration = private_json(self.value['registrationFile'])
        url = urllib.parse.urlsplit(registration['url'])
        if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port or url.username or url.password or url.query or url.fragment or url.path.strip('/'):
            raise ValueError('NATIVE_LOOPBACK_REQUIRED')
        headers = {'Authorization': 'Basic ' + base64.b64encode(('opencode:' + registration['password']).encode()).decode(), 'Content-Type': 'application/json'}
        request = urllib.request.Request(registration['url'].rstrip('/') + route, method=method,
                                        data=None if payload is None else json.dumps(payload).encode(), headers=headers)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, timeout=15) as response:
                raw = response.read((4 << 20) + 1)
        except urllib.error.HTTPError as error:
            if absent and error.code == 404:
                return None
            raise ValueError('NATIVE_OWNER_REQUEST_REFUSED') from None
        if len(raw) > 4 << 20:
            raise ValueError('NATIVE_RESPONSE_BUDGET')
        return json.loads(raw) if raw else None

    def verify(self):
        if owner_key(self.api('GET', '/api/experimental/owner/identity')) != self.owner:
            raise ValueError('SANDBOX_NATIVE_OWNER_CHANGED')

    def scope_budget(self, environment):
        name = self.value.get('scopeSlice')
        if not isinstance(name, str) or not re.fullmatch(r'opencode-ssh-visual(?:-[a-f0-9]{8,32})?\.slice', name):
            raise ValueError('SANDBOX_OWNED_AGGREGATE_SLICE_REQUIRED')
        keys = {'MemoryMax': 'scopeMemoryMax', 'MemorySwapMax': 'scopeMemorySwapMax', 'TasksMax': 'scopeTasksMax'}
        expected = {}
        for key, field in keys.items():
            limit = self.value.get(field)
            if type(limit) is not int or limit < (1 if key != 'MemorySwapMax' else 0):
                raise ValueError('SANDBOX_AGGREGATE_LIMIT_REQUIRED')
            expected[key] = str(limit)
        result = subprocess.run(['/usr/bin/systemctl', '--user', 'show', name, '--no-pager',
                                '--property=LoadState,ActiveState,ControlGroup,MemoryMax,MemorySwapMax,TasksMax'],
                                env=environment, capture_output=True, text=True, timeout=10, check=True)
        actual = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        if actual.get('LoadState') != 'loaded' or actual.get('ActiveState') != 'active' or not actual.get('ControlGroup', '').endswith('/' + name) or any(actual.get(key) != limit for key, limit in expected.items()):
            raise ValueError('SANDBOX_AGGREGATE_BUDGET_CHANGED')
        return name

    def session(self, sid):
        if not isinstance(sid, str) or not re.fullmatch(r'ses_[A-Za-z0-9_-]{1,128}', sid):
            raise ValueError('NATIVE_SESSION_REQUIRED')
        self.verify()
        result = self.api('GET', '/api/session/' + urllib.parse.quote(sid, safe=''))
        session = result.get('data', result)
        directory = session.get('directory') or (session.get('location') or {}).get('directory')
        if session.get('id') != sid or directory != self.directory:
            raise ValueError('SANDBOX_SESSION_LOCATION_CHANGED')
        return session

    def authorize(self, meta):
        scope = meta.get('opencode', {}) if isinstance(meta, dict) else {}
        if not isinstance(scope, dict) or scope.get('ownerID') != self.owner['owner_id'] or scope.get('ownerEpoch') != self.owner['epoch']['id'] or scope.get('directory') != self.directory:
            raise ValueError('SANDBOX_RPC_SCOPE_REQUIRED')
        self.session(scope.get('sessionID'))
        return scope

    def flush(self):
        with LOCK:
            write_private(self.custody, {'schema': 'opencode.ssh.visual-sandbox-custody/v1',
                          'ownerID': self.owner['owner_id'], 'ownerEpoch': self.owner['epoch']['id'],
                          'directory': self.directory, 'boxes': list(self.records.values())})


def process(pid):
    root = Path('/proc', str(pid))
    return {'pid': pid, 'startTicks': root.joinpath('stat').read_text().rsplit(')', 1)[1].split()[19],
            'executable': str(root.joinpath('exe').resolve(strict=True))}


def is_alive(record):
    try:
        return process(record['pid'])['startTicks'] == record['startTicks']
    except FileNotFoundError:
        return False


def install(binding):
    source = binding.value['sourceServer']
    if Path(source['path']).resolve(strict=True) != Path(source['path']) or digest(source['path']) != source['sha256']:
        raise ValueError('REVIEWED_SANDBOX_SOURCE_CHANGED')
    spec = importlib.util.spec_from_file_location('original_visual_sandbox', source['path'])
    vendor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vendor)
    Original = vendor.Sandbox

    class OwnedSandbox(Original):
        def __init__(self, args):
            scope = SCOPE.get()
            sid = args.get('session') or scope['sessionID']
            binding.session(sid)
            if args.get('directory', binding.directory) != binding.directory:
                raise ValueError('SANDBOX_DIRECTORY_OUTSIDE_OWNER')
            if args.get('cwd', binding.directory) != binding.directory:
                raise ValueError('SANDBOX_CWD_OUTSIDE_OWNER')
            self.session_id = sid
            self.owned_nonce = 'box_' + os.urandom(12).hex()
            self.record = {'id': self.owned_nonce, 'sessionID': sid, 'state': 'STARTING', 'processes': [], 'ptySpec': None,
                           'ownerID': binding.owner['owner_id'], 'ownerEpoch': binding.owner['epoch']['id'], 'directory': binding.directory}
            binding.records[self.owned_nonce] = self.record
            binding.flush()
            args = dict(args, session=sid)
            try:
                super().__init__(args)
                candidates = [*self.procs, *getattr(self, 'app_procs', [])]
                owned = []
                for p in candidates:
                    try:
                        identity = process(p.pid)
                    except FileNotFoundError:
                        continue
                    if identity not in owned:
                        owned.append(identity)
                self.record.update(id=self.id, state='OPEN', processes=owned,
                                   scopeUnits=list(getattr(self, 'units', [])), gui=bool(getattr(self, 'gui', False)))
                self.primary_processes = list(self.procs)
                binding.flush()
            except BaseException:
                self.record['state'] = 'UNRESOLVED'
                binding.flush()
                raise

        def _command(self, args):
            command = args.get('command')
            if command is not None:
                if not isinstance(command, list) or not command or len(command) > 1024 or any(not isinstance(x, str) or '\0' in x for x in command):
                    raise ValueError('SANDBOX_COMMAND_ARRAY_REQUIRED')
                # Graphical apps are hosted by this MCP, on its private display.
                # Their command, D-Bus and profile behavior stays the same as the
                # local tool. A terminal command executes in the Native owner.
                if args.get('gui'):
                    return command
                helper = binding.value['ptyClient']
                if digest(helper['path']) != helper['sha256']:
                    raise ValueError('SANDBOX_PTY_CLIENT_CHANGED')
                path = binding.root / (self.owned_nonce + '.pty.private.json')
                write_private(path, {'schema': 'opencode.ssh.visual-sandbox-pty/v1', 'sessionID': self.session_id,
                                     'command': command, 'bindingSha256': binding.sha256, 'state': 'PREPARED', 'ptyID': None})
                self.record['ptySpec'] = str(path)
                binding.flush()
                return [sys.executable, '-B', helper['path'], '--binding', binding.path, '--spec', str(path)]
            executable = binding.value['nativeExecutable']
            if digest(executable['path']) != executable['sha256']:
                raise ValueError('SANDBOX_NATIVE_EXECUTABLE_CHANGED')
            if binding.value.get('sshProfileFile'):
                profile = private_json(binding.value['sshProfileFile'])
                selected = profile['profiles'][binding.value['sshProfileName']]
                return [executable['path'], 'ssh', selected['target'], binding.directory,
                        '--profile', binding.value['sshProfileName'], '--session', self.session_id]
            registration = private_json(binding.value['registrationFile'])
            return [executable['path'], binding.directory, '--server', registration['url'], '--session', self.session_id]

        def spawn(self, name, argv, env, *, cwd=None, log=None, memory_max=None, stdin=None):
            if not vendor.SCOPED:
                raise ValueError('SANDBOX_SCOPED_PROCESS_CUSTODY_REQUIRED')
            scope = binding.scope_budget(vendor.SERVER_ENV)
            unit = f'visual-sandbox-{self.id}-{name}'
            if not re.fullmatch(r'visual-sandbox-sbx_[a-f0-9]+-[a-z]+', unit):
                raise ValueError('SANDBOX_SCOPE_NAME_INVALID')
            props = ['-p', f'MemoryMax={memory_max}'] if memory_max else []
            helper = binding.value['environmentClient']
            if Path(helper['path']).resolve(strict=True) != Path(helper['path']) or digest(helper['path']) != helper['sha256']:
                raise ValueError('SANDBOX_ENVIRONMENT_CLIENT_CHANGED')
            environment_file = binding.root / (self.owned_nonce + '.' + name + '.' + os.urandom(8).hex() + '.environment.private.json')
            write_private(environment_file, {'schema': 'opencode.ssh.visual-sandbox-scope-exec/v1',
                          'bindingSha256': binding.sha256, 'unit': unit + '.scope',
                          'command': list(argv), 'environment': dict(env)})
            command = ['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--collect',
                       f'--unit={unit}', f'--slice={scope}', *props, '--', sys.executable, '-I', '-B', helper['path'],
                       '--binding', binding.path, '--environment', str(environment_file),
                       '--environment-sha256', digest(environment_file)]
            self.units.append(unit)
            self.record['scopeUnits'] = list(self.units)
            self.record.setdefault('environmentFiles', []).append(str(environment_file))
            binding.flush()
            return subprocess.Popen(command, env=vendor.SERVER_ENV, cwd=cwd,
                                    stdout=log if log is not None else subprocess.DEVNULL,
                                    stderr=log if log is not None else subprocess.DEVNULL,
                                    stdin=stdin, start_new_session=True)

        def _start(self, args):
            self.env['OPENCODE_DISABLE_AUTOUPDATE'] = '1'
            self.env['OPENCODE_TUI_CHANNEL'] = 'dev'
            self.env['OPENCODE_PASSWORD'] = private_json(binding.value['registrationFile'])['password']
            if binding.value.get('sshProfileFile'):
                self.env['OPENCODE_CONFIG_DIR'] = str(Path(binding.value['sshProfileFile']).parent)
            # SSH broker Unix sockets require a short state prefix.
            state = Path(self.root) / 'state'
            state.mkdir(mode=0o700, exist_ok=True)
            self.env['XDG_STATE_HOME'] = str(state)
            # The graphical terminal is local; its Native directory can be remote.
            return super()._start(dict(args, cwd=str(binding.root), directory=binding.directory))

        def alive(self):
            # Clipboard replacement can retire a clipboard owner. It does not
            # retire the sandbox's X server, terminal or window manager.
            return all(p.poll() is None for p in getattr(self, 'primary_processes', self.procs))

        def close(self):
            self.record['state'] = 'CLOSING'
            binding.flush()
            try:
                super().close()
                units = list(getattr(self, 'units', []))
                if units:
                    if any(not re.fullmatch(f'visual-sandbox-{re.escape(self.id)}-[a-z]+', unit) for unit in units):
                        raise ValueError('SANDBOX_CLOSE_SCOPE_CHANGED')
                    subprocess.run(['/usr/bin/systemctl', '--user', 'stop', *[unit + '.scope' for unit in units]],
                                   env=vendor.SERVER_ENV, capture_output=True, timeout=30)
                    for unit in units:
                        readback = subprocess.run(['/usr/bin/systemctl', '--user', 'show', unit + '.scope', '--no-pager',
                                                  '--property=ActiveState,ControlGroup'], env=vendor.SERVER_ENV,
                                                  capture_output=True, text=True, timeout=10)
                        state = dict(line.split('=', 1) for line in readback.stdout.splitlines() if '=' in line)
                        if state.get('ActiveState') not in ('inactive', 'failed') or state.get('ControlGroup'):
                            raise ValueError('SANDBOX_SCOPE_CLOSE_UNRESOLVED')
                for child in getattr(self, 'app_procs', []):
                    child.wait(timeout=10)
                alive = any(is_alive(p) for p in self.record['processes'])
                unresolved = False
                if self.record.get('ptySpec'):
                    job = private_json(self.record['ptySpec'])
                    query = '?' + urllib.parse.urlencode({'location[directory]': binding.directory})
                    if job.get('ptyID'):
                        binding.verify()
                        binding.api('DELETE', '/api/pty/' + urllib.parse.quote(job['ptyID'], safe='') + query, absent=True)
                        unresolved = binding.api('GET', '/api/pty/' + urllib.parse.quote(job['ptyID'], safe='') + query, absent=True) is not None
                        job['state'] = 'UNRESOLVED' if unresolved else 'CLOSED'
                        write_private(self.record['ptySpec'], job)
                    elif job['state'] != 'PREPARED':
                        unresolved = job['state'] != 'CLOSED'
                self.record['state'] = 'UNRESOLVED' if alive or unresolved else 'CLOSED'
            except BaseException:
                self.record['state'] = 'UNRESOLVED'
                raise
            finally:
                binding.flush()

    class ScopedSubprocess:
        def __getattr__(self, name):
            return getattr(subprocess, name)

        def Popen(self, argv, **kwargs):
            if isinstance(argv, list) and argv and Path(argv[0]).name == 'xclip':
                display = (kwargs.get('env') or {}).get('DISPLAY')
                matches = [box for box in vendor.SANDBOXES.values() if box.env.get('DISPLAY') == display]
                if len(matches) != 1:
                    raise ValueError('SANDBOX_CLIPBOARD_OWNER_REQUIRED')
                box = matches[0]
                suffix = ''.join(chr(97 + int(char, 16)) for char in os.urandom(6).hex())
                command = [*argv, '-quiet']  # foreground: scope and Popen own the real clipboard process
                child = box.spawn('clipboard' + suffix, command, kwargs['env'],
                                  stdin=kwargs.get('stdin'), log=kwargs.get('stdout'), memory_max='64M')
                box.record['processes'].append(process(child.pid))
                binding.flush()
                return child
            return subprocess.Popen(argv, **kwargs)

    if hasattr(Original, 'spawn'):
        vendor.subprocess = ScopedSubprocess()
    vendor.Sandbox = OwnedSandbox
    return vendor


def main(binding_file):
    binding = Binding(binding_file)
    binding.verify()
    vendor = install(binding)
    output = threading.Lock()
    closing = threading.Event()

    def emit(value):
        with output:
            sys.stdout.write(json.dumps(value, ensure_ascii=False) + '\n')
            sys.stdout.flush()

    def shutdown(*_args):
        closing.set()
        for box in list(vendor.SANDBOXES.values()):
            try:
                box.close()
            except BaseException:
                pass
        binding.flush()

    signal.signal(signal.SIGTERM, lambda *_args: (shutdown(), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda *_args: (shutdown(), sys.exit(0)))
    threading.Thread(target=vendor.reaper, daemon=True).start()

    try:
        for line in sys.stdin:
            if closing.is_set():
                break
            request = json.loads(line)
            rid, method = request.get('id'), request.get('method')
            if rid is None:
                continue
            params = request.get('params') or {}
            try:
                if method == 'initialize':
                    result = {'protocolVersion': params.get('protocolVersion', '2025-06-18'),
                              'capabilities': {'tools': {'listChanged': False}},
                              'serverInfo': {'name': 'visual-sandbox', 'version': vendor.VERSION},
                              'instructions': 'The default screen belongs to this SSH or local Native owner and session.'}
                elif method == 'ping':
                    result = {}
                elif method == 'tools/list':
                    result = {'tools': [{'name': name, 'description': description, 'inputSchema': schema,
                              'annotations': {'readOnlyHint': name in ('sandbox_screenshot', 'sandbox_text', 'sandbox_list', 'desktop_windows', 'window_capture'), 'openWorldHint': False}}
                              for name, (_function, description, schema) in vendor.TOOLS.items()]}
                elif method == 'tools/call':
                    scope = binding.authorize(params.get('_meta'))
                    name, args = params.get('name'), params.get('arguments') or {}
                    if name not in vendor.TOOLS or not isinstance(args, dict):
                        raise ValueError('SANDBOX_TOOL_REQUIRED')
                    if set(args) - set(vendor.TOOLS[name][2]['properties']):
                        raise ValueError('SANDBOX_ARGUMENT_FIELDS_INVALID')
                    token = SCOPE.set(scope)
                    try:
                        result = {'content': vendor.TOOLS[name][0](dict(args))}
                    finally:
                        SCOPE.reset(token)
                else:
                    emit({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32601, 'message': 'Method not found'}})
                    continue
                emit({'jsonrpc': '2.0', 'id': rid, 'result': result})
            except Exception as error:
                if isinstance(error, vendor.ToolError) and hasattr(vendor, 'result_error'):
                    result = vendor.result_error(error)
                else:
                    code = str(error) if isinstance(error, ValueError) else getattr(error, 'code', 'SANDBOX_TOOL_FAILED')
                    result = {'isError': True, 'content': [{'type': 'text', 'text': code}]}
                emit({'jsonrpc': '2.0', 'id': rid, 'result': result})
    finally:
        shutdown()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--binding', required=True)
    args = parser.parse_args()
    main(args.binding)
