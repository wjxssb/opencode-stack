#!/usr/bin/python3
"""Bounded transport/orchestration of the existing public OCU MCP, not a controller.

No GI, Xlib, accessibility, screenshot or input implementation is imported here.
The shared Node process owner terminates our process group on hard cancellation.
Atomic bounded receipts retain observations/actions across that termination.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import select
import resource
import signal
import subprocess
import sys
import time


class DesktopError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def identity(pid):
    try:
        raw = Path(f'/proc/{pid}/stat').read_text()
        values = raw[raw.rfind(')') + 2:].split()
        return {'pid': int(pid), 'start_ticks': values[19], 'state': values[0],
                'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
    except (OSError, ValueError, IndexError):
        raise DesktopError('PROCESS_IDENTITY_UNAVAILABLE', 'Cannot establish exact native process identity')


class OcuRPC:
    """One published stdio server lifetime, bounded lines and deadlines, zero retries."""
    def __init__(self, cli, deadline):
        self.deadline = deadline
        self.sequence = 0
        self.pending = None
        self.buffer = bytearray()
        self.child = subprocess.Popen([sys.executable, '-B', cli, 'mcp'], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.process = identity(self.child.pid)
        self.closed = False

    def send(self, value):
        try:
            self.child.stdin.write((json.dumps(value, separators=(',', ':')) + '\n').encode())
            self.child.stdin.flush()
        except (BrokenPipeError, OSError):
            raise DesktopError('OCU_TRANSPORT_LOST', 'Owned native desktop transport exited')

    def request(self, method, params):
        self.sequence += 1
        self.pending = self.sequence
        self.send({'jsonrpc': '2.0', 'id': self.sequence, 'method': method, 'params': params})
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                self.send({'jsonrpc': '2.0', 'method': 'notifications/cancelled',
                           'params': {'requestId': self.pending}})
                raise DesktopError('TIMEOUT', 'Desktop capture deadline exceeded; no automatic replay')
            if b'\n' not in self.buffer:
                if not select.select([self.child.stdout], [], [], min(remaining, .2))[0]:
                    continue
                data = os.read(self.child.stdout.fileno(), 65536)
                if not data:
                    raise DesktopError('OCU_TRANSPORT_LOST', 'Native desktop exited before response')
                self.buffer.extend(data)
                if len(self.buffer) > 9 * 1024 * 1024:
                    raise DesktopError('OCU_OUTPUT_LIMIT', 'Native response exceeds bounded transport size')
                continue
            line, _, tail = self.buffer.partition(b'\n')
            self.buffer = bytearray(tail)
            response = json.loads(line)
            if response.get('id') != self.pending:
                raise DesktopError('OCU_PROTOCOL_ERROR', 'Unexpected response identity')
            self.pending = None
            if 'error' in response:
                raise DesktopError('OCU_PROTOCOL_ERROR', str(response['error'].get('message', 'RPC error'))[:500])
            return response['result']

    def call(self, name, arguments):
        result = self.request('tools/call', {'name': name, 'arguments': arguments})
        content = result.get('content', [])
        data = json.loads(next(x['text'] for x in content if x.get('type') == 'text'))
        if result.get('isError'):
            raise DesktopError(str(data.get('code', 'OCU_FAILED')).upper(), str(data.get('message', 'Desktop operation failed'))[:600])
        return data, [x for x in content if x.get('type') == 'image']

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.pending is not None:
                self.send({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': self.pending}})
            self.child.stdin.close()
            self.child.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired, DesktopError):
            self.child.terminate()
            try:
                self.child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        finally:
            self.child.stdout.close()


class Capture:
    def __init__(self, request):
        self.spec = request['spec']
        self.directory = Path(request['directory'])
        self.started = time.monotonic()
        self.deadline = self.started + self.spec['timeout_ms'] / 1000
        self.rpc = None
        self.current = None
        self.window = None
        self.target_process = None
        self.last_inventory = []
        self.bytes = 0
        self.receipt = {'schema': 1, 'status': 'running', 'observations': [], 'actions': [],
                        'warnings': [], 'omitted_frames': 0, 'omitted_nodes': 0,
                        'controller': {'version': request['version'], 'cli': request['cli']}}

    def elapsed(self):
        return round((time.monotonic() - self.started) * 1000, 3)

    def save(self):
        raw = json.dumps(self.receipt, ensure_ascii=False, separators=(',', ':')).encode()
        if len(raw) > 3 * 1024 * 1024:
            raise DesktopError('DESKTOP_MANIFEST_LIMIT', 'Desktop observation metadata exceeded 3 MiB budget')
        temporary = self.directory / 'receipt.pending'
        temporary.write_bytes(raw)
        os.replace(temporary, self.directory / 'receipt.json')

    def inventory(self):
        data, _ = self.rpc.call('desktop_windows', {})
        windows = data.get('windows', [])
        if data.get('truncated') or data.get('errors'):
            self.receipt['warnings'].append({'code': 'WINDOW_INVENTORY_INCOMPLETE', 'message': 'Native window inventory is incomplete'})
        self.last_inventory = windows
        return windows

    def select_window(self, windows):
        selector = self.spec['source']['window']
        candidates = [w for w in windows if not w.get('surface') and
                      all(w.get(k) == v for k, v in selector.items() if k in ('pid', 'title', 'app'))]
        # Native inventory already merges AT-SPI/X11 when their PID/title agree.
        if len(candidates) != 1:
            raise DesktopError('AMBIGUOUS_WINDOW' if candidates else 'WINDOW_NOT_FOUND',
                               f'Exact desktop selector matched {len(candidates)} windows; no first-match fallback')
        selected = candidates[0]
        proc = identity(selected['pid'])
        if 'start_ticks' in selector and str(selector['start_ticks']) != proc['start_ticks']:
            raise DesktopError('STALE_WINDOW', 'Target PID has a different process start time')
        self.target_process = proc
        self.window = selected
        self.receipt['target_process'] = proc
        self.receipt['target_window'] = selected

    def check_target(self):
        now = identity(self.target_process['pid'])
        if any(now[key] != self.target_process[key] for key in ('pid', 'start_ticks', 'boot_id')) or now['state'] == 'Z':
            raise DesktopError('STALE_WINDOW', 'Target process changed or exited; capture stopped')
        return now

    def store_observation(self, data, images, label, inventory=None):
        observed = data.get('observation', data)
        if 'snapshot_id' not in observed:
            return
        self.current = observed
        if len(self.receipt['observations']) >= self.spec['max_frames']:
            self.receipt['omitted_frames'] += 1
            return
        # Native text can be huge. Preserve bounded nodes with explicit omissions.
        nodes = observed.get('tree', [])
        safe = []
        for node in nodes[:self.spec['max_nodes']]:
            item = dict(node)
            for key in ('name', 'text', 'description'):
                if isinstance(item.get(key), str) and len(item[key]) > 1000:
                    item[key] = item[key][:1000]
                    item[key + '_truncated'] = True
            safe.append(item)
        self.receipt['omitted_nodes'] += max(0, len(nodes) - len(safe))
        observed = dict(observed, tree=safe)
        inventory = self.last_inventory if inventory is None else inventory
        entry = {'t_ms': self.elapsed(), 'label': label, 'observation': observed,
                 'process': self.check_target(), 'windows': inventory[:80]}
        if self.receipt['actions']:
            entry['action_index'] = len(self.receipt['actions']) - 1
        if len(inventory or []) > 80:
            self.receipt['warnings'].append({'code': 'WINDOW_LIMIT', 'omitted': len(inventory) - 80})
        if images:
            image = images[0]
            if image.get('mimeType') != 'image/png':
                raise DesktopError('OCU_IMAGE_FORMAT', 'Expected native PNG capture')
            raw = base64.b64decode(image['data'], validate=True)
            if len(raw) > 5 * 1024 * 1024 or self.bytes + len(raw) > self.spec['max_capture_bytes']:
                raise DesktopError('DESKTOP_CAPTURE_QUOTA', 'Desktop image capture budget exceeded')
            if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
                raise DesktopError('OCU_IMAGE_FORMAT', 'Native capture has invalid PNG signature')
            name = f"frame-{len(self.receipt['observations']):03d}.png"
            (self.directory / name).write_bytes(raw)
            self.bytes += len(raw)
            entry['image'] = {'file': name, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        elif observed.get('screenshot_error'):
            self.receipt['warnings'].append({'code': 'SCREENSHOT_UNAVAILABLE', 'native': observed['screenshot_error']})
        self.receipt['observations'].append(entry)
        self.save()

    def observe(self, label):
        self.check_target()
        args = {'window_id': self.window['window_id'], 'screenshot': True, 'max_nodes': self.spec['max_nodes']}
        for key in ('visual_goal', 'visual_target', 'fallback_reason'):
            if key in self.spec:
                args[key] = self.spec[key]
        data, images = self.rpc.call('desktop_observe', args)
        inventory = self.inventory()
        self.store_observation(data, images, label, inventory)

    def sample(self, milliseconds, label):
        end = time.monotonic() + milliseconds / 1000
        while time.monotonic() < end:
            if time.monotonic() >= self.deadline:
                raise DesktopError('TIMEOUT', 'Desktop capture deadline exceeded')
            time.sleep(min(self.spec['sample_interval_ms'] / 1000, max(0, end - time.monotonic())))
            if len(self.receipt['observations']) < self.spec['max_frames']:
                self.observe(label)
            else:
                self.receipt['omitted_frames'] += 1

    def run(self, cli):
        try:
            self.rpc = OcuRPC(cli, self.deadline)
            self.receipt['controller']['process'] = self.rpc.process
            self.save()
            initialized = self.rpc.request('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'opencode-visual', 'version': '1'}})
            if initialized.get('serverInfo', {}).get('version') != self.receipt['controller']['version']:
                raise DesktopError('DEPENDENCY_VERSION', 'Native desktop server is not the pinned version')
            self.receipt['doctor'], _ = self.rpc.call('desktop_doctor', {})
            if self.receipt['doctor'].get('capabilities', {}).get('platform') != 'x11':
                raise DesktopError('DESKTOP_UNSUPPORTED', 'This adapter is qualified only for native X11')
            windows = self.inventory()
            self.select_window(windows)
            self.observe('initial')
            for index, step in enumerate(self.spec['scenario']):
                self.check_target()
                action = {'index': index, 'action': step['action'], 'target': {k: step[k] for k in ('name', 'role') if k in step}, 't_ms': self.elapsed(),
                          'status': 'running', 'execution_status': 'not_started', 'replay_allowed': False}
                self.receipt['actions'].append(action)
                self.save()
                if step['action'] == 'wait':
                    self.sample(step['duration_ms'], step.get('label', f'wait-{index}'))
                    action.update(status='completed', execution_status='checked', verification_status='completed')
                else:
                    # Each mutation uses the immediately preceding native observation.
                    arguments = {k: v for k, v in step.items() if k not in ('label', 'observe_ms')}
                    arguments['snapshot_id'] = self.current['snapshot_id']
                    action.update(execution_status='attempted', verification_status='pending')
                    self.save()
                    result, images = self.rpc.call('desktop_action', arguments)
                    native = result.get('action_result', {})
                    action['native_result'] = native
                    action['execution_status'] = 'applied' if native.get('status') in ('performed', 'verified', 'change_observed') else 'attempted'
                    action['verification_status'] = 'completed' if native.get('verified') else 'incomplete'
                    action['status'] = 'completed' if native.get('verified') else 'uncertain'
                    self.save()
                    self.store_observation(result, images, step.get('label', f'action-{index}'))
                    # Capture pixels even after uncertain dispatch. Never send remaining actions.
                    self.observe(step.get('label', f'action-{index}'))
                    if not native.get('verified'):
                        raise DesktopError('DESKTOP_ACTION_UNVERIFIED', 'Native action outcome is unverified; inspect partial evidence before deciding any further action')
                    self.sample(step.get('observe_ms', 0), step.get('label', f'action-{index}'))
                action['end_t_ms'] = self.elapsed()
                self.save()
            self.sample(self.spec['duration_ms'], 'sample')
            if len(self.receipt['observations']) < self.spec['max_frames']:
                self.observe('final')
            self.receipt['status'] = 'completed'
        except Exception as error:
            self.receipt['status'] = 'failed'
            self.receipt['error'] = {'code': getattr(error, 'code', 'DESKTOP_CAPTURE_FAILED'), 'message': str(error)[:600]}
            if self.receipt['actions'] and self.receipt['actions'][-1]['status'] == 'running':
                self.receipt['actions'][-1].update(status='failed', outcome='UNKNOWN', verification_status='incomplete', end_t_ms=self.elapsed())
        finally:
            if self.rpc:
                self.rpc.close()
                self.receipt['controller']['exit_code'] = self.rpc.child.returncode
            self.receipt['duration_ms'] = self.elapsed()
            self.receipt['capture_bytes'] = self.bytes
            own, native = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
            self.receipt['resource_usage'] = {'cpu_ms': round(1000 * (own.ru_utime + own.ru_stime + native.ru_utime + native.ru_stime), 3),
                                              'largest_process_peak_rss_bytes': max(own.ru_maxrss, native.ru_maxrss) * 1024,
                                              'peak_scope': 'largest individual worker/controller process; not simultaneous total RSS',
                                              'block_input_bytes': 512 * (own.ru_inblock + native.ru_inblock),
                                              'block_output_bytes': 512 * (own.ru_oublock + native.ru_oublock)}
            self.save()


if __name__ == '__main__':
    request = json.load(sys.stdin)
    Capture(request).run(request['cli'])
