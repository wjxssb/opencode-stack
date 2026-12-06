#!/usr/bin/env python3
"""Isolated exact-binary host qualification with fixture OpenAI/recall servers.

Never starts a production model, changes production configuration, or signals a
process not started and identity-checked by this harness. Every write is rooted
in this candidate workspace. Functional wire proof is separate from model quality.
"""
from __future__ import annotations

import base64
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[2]))
sys.path.insert(0, str(ROOT))
from src.normalizer import make_scope

CORE = ROOT/'core'
HOST_PORT, MODEL_PORT, BRIDGE_PORT = 18889, 18890, 18891
SENTINEL = 'QUAL_MEMORY_SENTINEL_20261007'


def stamp():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(2**20), b''):
            h.update(chunk)
    return h.hexdigest()


def proc_identity(pid):
    stat = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    return {'pid': pid, 'start_ticks': int(stat[19]), 'exe': os.readlink(f'/proc/{pid}/exe')}


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def require_ports_free():
    for port in (HOST_PORT, MODEL_PORT, BRIDGE_PORT):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('127.0.0.1', port))


class LabServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FixtureHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path.endswith('/models'):
            self.reply({'object': 'list', 'data': [{'id': 'mock', 'object': 'model'}]})
        else:
            self.reply({'fixture': True})

    def reply(self, body, code=200):
        raw = json.dumps(body).encode()
        # Bound each fixture connection. Otherwise shutdown of the listening
        # socket leaves an existing HTTP/1.1 connection serving later recalls,
        # which would not actually simulate an unavailable backend.
        self.close_connection = True
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Connection', 'close')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        n = int(self.headers.get('content-length', 0))
        if n > 2_000_000:
            return self.reply({'error': 'fixture_input_limit'}, 413)
        body = json.loads(self.rfile.read(n))
        lab = self.server.lab
        if self.server.role == 'bridge':
            if self.path != '/recall':
                return self.reply({'error': 'fixture_route'}, 404)
            if hasattr(lab, 'bridge_reply'):
                return self.reply(lab.bridge_reply(body, self.headers))
            lab.bridge_calls.append({'scope': body.get('scope'), 'session_id': body.get('session_id'),
                                     'token_budget': body.get('token_budget'), 'at': stamp()})
            return self.reply({'status': 'available', 'scope': body['scope'],
                              'current_facts': [{'text': SENTINEL + ': candidate → qualification → promote → restart',
                                                 'source_ids': ['fixture:e1']}],
                              'relevant_episodes': [], 'procedures': [], 'code_context': [],
                              'sources': [{'id': 'fixture:e1', 'kind': 'fixture', 'independent': False}]})
        if self.path != '/v1/chat/completions':
            return self.reply({'error': 'fixture_route', 'path': self.path}, 404)
        # Only fixture prompts are sent to this server. No production transcript.
        lab.wires.append({'at': stamp(), 'path': self.path, 'body': body,
                          'headers': {k: v for k, v in self.headers.items()
                                      if k.lower().startswith('x-opencode-')}})
        text = 'FIXTURE_RESPONSE: Isolated functional qualification. Preserve the candidate policy and continue safely.'
        # This fixture proves the native compaction lifecycle, not summary quality.
        # The real host validates its structured summary template before commit.
        if 'You MUST use this format for your response' in json.dumps(body.get('messages', [])):
            text = '''## Objective
- Qualify the isolated candidate host.
## Requirements
- Keep production read-only.
## Decisions
- Use local fixture services.
## Work State
### Completed
- Candidate replied.
### Active
- Validate lifecycle.
### Blocked
- (none)
## Next Move
1. Continue qualification.
## Relevant Files
- (none)
## Important Context
- Fixture model; quality untested.'''
        specification = lab.model_reply(body) if hasattr(lab, 'model_reply') else {}
        text = specification.get('text', text)
        call = specification.get('call')
        delta = {'role': 'assistant', 'content': text}
        finish_reason = 'stop'
        if call:
            delta = {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': call['id'],
                     'type': 'function', 'function': {'name': call['name'],
                     'arguments': json.dumps(call['arguments'])}}]}
            finish_reason = 'tool_calls'
        base = {'id': 'chatcmpl-fixture-' + str(len(lab.wires)), 'object': 'chat.completion.chunk',
                'created': int(time.time()), 'model': 'mock'}
        if not body.get('stream'):
            return self.reply({**base, 'object': 'chat.completion',
                               'choices': [{'index': 0, 'message': delta, 'finish_reason': finish_reason}],
                               'usage': {'prompt_tokens': 500, 'completion_tokens': 30, 'total_tokens': 530}})
        chunks = [dict(base, choices=[{'index': 0, 'delta': delta, 'finish_reason': None}]),
                  dict(base, choices=[{'index': 0, 'delta': {}, 'finish_reason': finish_reason}],
                       usage={'prompt_tokens': 500, 'completion_tokens': 30, 'total_tokens': 530})]
        raw = (''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks) + 'data: [DONE]\n\n').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Lab:
    def __init__(self, *, artifact=None, expected_sha256=None, external_bridge_url=None,
                 external_scope=None, external_query=None, bridge_token_file=None, token_cap=1800,
                 result_subdir=None, adapter_dir=None):
        self.adapter_dir = Path(adapter_dir).resolve() if adapter_dir else ROOT/'adapter'
        if not self.adapter_dir.is_relative_to(ROOT):
            raise ValueError('adapter_must_be_candidate_local')
        self.run = ROOT / 'state' / ('host-' + datetime.now().strftime('%Y%m%d-%H%M%S'))
        self.results = ROOT / 'results'
        self.results.mkdir(exist_ok=True)
        if result_subdir:
            if not re.fullmatch(r'[a-z0-9_-]+', result_subdir):
                raise ValueError('invalid_result_subdirectory')
            self.results = self.results/result_subdir
            self.results.mkdir(exist_ok=True)
        self.run.mkdir(parents=True)
        self.home = self.run / 'home'
        self.project = self.home / 'project'
        self.config = self.run / 'config'
        for p in (self.project, self.config, self.run/'data', self.run/'cache', self.run/'xdg-config',
                  self.run/'xdg-state', self.run/'tmp', self.run/'bin'):
            p.mkdir(parents=True, exist_ok=True)
        self.password = secrets.token_urlsafe(32)
        self.auth = 'Basic ' + base64.b64encode(('opencode:' + self.password).encode()).decode()
        self.scope = make_scope('candidate-functional', str(self.project), branch='fixture', trust_domain='host').as_dict()
        self.artifact = Path(artifact).resolve() if artifact else None
        if self.artifact and not self.artifact.is_relative_to(ROOT):
            raise ValueError('explicit_artifact_must_be_preserved_inside_candidate')
        self.expected_sha256 = expected_sha256 or 'c382bb2770b279da6a9e57df3d688f1aabff703376c6af74fc61d6794f5585d6'
        self.external_bridge_url, self.external_query = external_bridge_url, external_query
        self.token_cap = token_cap
        if token_cap not in (400, 800, 1200, 1800, 3000, 6000):
            raise ValueError('unsupported_qualification_token_cap')
        self.bridge_token = None
        if bridge_token_file:
            token_path = Path(bridge_token_file).resolve()
            if not token_path.is_relative_to(ROOT) or 'private' not in token_path.relative_to(ROOT).parts[:-1]:
                raise ValueError('bridge_token_file_must_be_candidate_private')
            self.bridge_token = token_path.read_text().strip()
            if not self.bridge_token or '\n' in self.bridge_token or '\r' in self.bridge_token:
                raise ValueError('invalid_bridge_token')
        if external_bridge_url:
            parsed = urllib.parse.urlsplit(external_bridge_url)
            if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port or parsed.username or parsed.path not in ('', '/'):
                raise ValueError('external_bridge_requires_explicit_loopback_origin')
            if not isinstance(external_scope, dict) or set(external_scope) != set(self.scope):
                raise ValueError('external_bridge_requires_complete_explicit_scope')
            self.scope = dict(external_scope)
            self.results = ROOT/'results/host-external-bridge'
            self.results.mkdir(exist_ok=True)
        self.wires, self.bridge_calls, self.identities = [], [], []
        self.proc, self.identity = None, None
        self.model_server = self.bridge_server = None
        self.report = {'started_at': stamp(), 'kind': 'REAL_COMPILED_HOST_WITH_FIXTURE_MODEL_AND_MEMORY',
                       'model_quality': 'NOT_TESTED', 'production_mutation': 'NONE', 'checks': {}}

    def redact(self, value):
        raw = json.dumps(value, ensure_ascii=False)
        for secret in (self.password, self.bridge_token):
            if secret:
                raw = raw.replace(secret, '[REDACTED]')
        return json.loads(raw)

    def prepare(self):
        require_ports_free()
        # An immutable artifact can be used after an external production change;
        # it is then explicitly NOT described as the current production binary.
        # Without one, discover the live PID from an authenticated read-only API,
        # and fail closed unless its hash matches the explicitly bound artifact.
        if self.artifact:
            artifact_source = str(self.artifact)
            prod = {'binding': 'PRESERVED_CANDIDATE_ARTIFACT_NOT_CURRENT_PRODUCTION',
                    'path': artifact_source, 'sha256': sha(artifact_source)}
        else:
            cfg = json.loads(Path('/home/frank/.config/opencode/service-local.json').read_text())
            if cfg.get('hostname', '127.0.0.1') != '127.0.0.1':
                raise RuntimeError('production_registry_not_expected_loopback')
            authorization = 'Basic ' + base64.b64encode(('opencode:' + cfg['password']).encode()).decode()
            req = urllib.request.Request(f"http://127.0.0.1:{int(cfg['port'])}/api/info", headers={'Authorization': authorization})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=3) as response:
                info = json.load(response)
            prod = proc_identity(int(info['pid']))
            artifact_source = f"/proc/{prod['pid']}/exe"
            prod.update(sha256=sha(artifact_source), api_version=info.get('version'))
        expected = self.expected_sha256
        if prod['sha256'] != expected:
            raise RuntimeError('production_artifact_changed_requires_rebinding')
        self.binary = self.run/'bin/opencode'
        shutil.copyfile(artifact_source, self.binary)
        self.binary.chmod(0o755)
        assert sha(self.binary) == expected
        self.report['production_source_readonly'] = prod
        self.report['copied_binary'] = {'path': str(self.binary), 'sha256': expected}
        config = {
            'model': 'fixture/mock', 'update': 'disable', 'share': 'disabled', 'snapshots': False,
            'lsp': False, 'formatter': False, 'warming': False,
            'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}],
            'agents': {'build': {'model': 'fixture/mock'}, 'title': {'model': 'fixture/mock'}},
            'providers': {'fixture': {'name': 'Isolated fixture', 'package': '@opencode/ai/providers/openai-compatible',
                                     'settings': {'baseURL': f'http://127.0.0.1:{MODEL_PORT}/v1', 'apiKey': 'fixture-only'},
                                     'models': {'mock': {'modelID': 'mock', 'name': 'Functional fixture',
                                                       'capabilities': {'tools': True, 'input': ['text'], 'output': ['text']},
                                                       'limit': {'context': 65536, 'output': 1024}}}}},
            'plugins': [{'package': str(self.adapter_dir), 'options': {
                'directory': str(self.project), 'scope': self.scope, 'bridgeURL': self.external_bridge_url or f'http://127.0.0.1:{BRIDGE_PORT}',
                'autoRecall': True, 'deadlineMs': 1000, 'tokenCap': self.token_cap,
                **({'bridgeToken': '{env:CANDIDATE_MEMORY_BRIDGE_TOKEN}'} if self.bridge_token else {})}}],
            'compaction': {'auto': False, 'buffer': 1600, 'keep': {'tokens': 1000},
                           'acp': {'main': False, 'review': False, 'subagent': False}},
        }
        write_json(self.config/'opencode.json', config)
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'SHELL': '/bin/bash',
                    'OPENCODE_TEST_HOME': str(self.home),
                    'XDG_DATA_HOME': str(self.run/'data'), 'XDG_CACHE_HOME': str(self.run/'cache'),
                    'XDG_CONFIG_HOME': str(self.run/'xdg-config'), 'XDG_STATE_HOME': str(self.run/'xdg-state'),
                    'TMPDIR': str(self.run/'tmp'), 'OPENCODE_CONFIG_DIR': str(self.config),
                    'OPENCODE_DB': str(self.run/'data/candidate.db'),
                    'OPENCODE_CONFIG_PROJECT_DISABLE': '1', 'OPENCODE_DISABLE_MODELS_FETCH': '1',
                    'OPENCODE_FILEWATCHER_DISABLE': '1', 'OPENCODE_DISABLE_FFF': '1',
                    'OPENCODE_SERVER_PASSWORD': self.password}
        if self.bridge_token:
            self.env['CANDIDATE_MEMORY_BRIDGE_TOKEN'] = self.bridge_token
        sources = ['packages/util/src/global.ts', 'packages/util/src/global-roots.ts',
                   'packages/core/src/config/discovery.ts', 'packages/core/src/config/plugin/instruction.ts',
                   'packages/server/src/routes.ts', 'packages/cli/src/server-process.ts',
                   'packages/cli/src/database-path.ts']
        isolation = {'checked_before_start': stamp(), 'production_source': prod,
                     'source_bindings': [{'path': str(CORE/p), 'sha256': sha(CORE/p)} for p in sources],
                     'environment': {k: v for k, v in self.env.items() if 'PASSWORD' not in k and 'TOKEN' not in k},
                     'facts': ['Global.home uses OPENCODE_TEST_HOME', 'all XDG roots explicitly candidate-local',
                               'TMPDIR controls os.tmpdir', 'project config and instruction discovery disabled',
                               'explicit configuration and DB inside candidate', 'no inherited credentials/provider env',
                               'single candidate plugin; fixture provider only; no production tool execution'],
                     'config_sha256': sha(self.config/'opencode.json')}
        write_json(self.results/'host-source-isolation.json', isolation)

    def start_fixture(self, role, port):
        server = LabServer(('127.0.0.1', port), FixtureHandler)
        server.role, server.lab = role, self
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def request(self, method, path, body=None, timeout=10):
        if self.proc is None or self.proc.poll() is not None:
            raise RuntimeError('candidate_not_running')
        req = urllib.request.Request(f'http://127.0.0.1:{HOST_PORT}'+path,
                                     data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={'Authorization': self.auth, 'Content-Type': 'application/json'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as response:
                raw = response.read(8_000_000)
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read(1000).decode(errors='replace')
            raise RuntimeError(f'candidate_http_{exc.code}: {detail}') from None

    def start_candidate(self):
        logfile = open(self.run/f'host-{len(self.identities)}.log', 'ab')
        self.proc = subprocess.Popen([str(self.binary), 'serve', '--hostname', '127.0.0.1', '--port', str(HOST_PORT)],
                                     cwd=self.project, env=self.env, stdout=logfile, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        logfile.close()
        for _ in range(100):
            if self.proc.poll() is not None:
                raise RuntimeError('candidate_exited_early')
            try:
                info = self.request('GET', '/api/info', timeout=1)
                break
            except Exception:
                time.sleep(.1)
        else:
            raise RuntimeError('candidate_health_timeout')
        self.identity = proc_identity(self.proc.pid)
        assert self.identity['exe'] == str(self.binary)
        assert info['pid'] == self.proc.pid
        assert sha(self.identity['exe']) == self.report['copied_binary']['sha256']
        self.identities.append({**self.identity, 'api': info})
        self.verify_isolation()

    def verify_isolation(self):
        q = '?' + urllib.parse.urlencode({'location[directory]': str(self.project)})
        plugins = self.request('GET', '/api/plugin'+q)
        # Location plugin activation is asynchronous relative to first discovery.
        for _ in range(50):
            if str(self.adapter_dir) in json.dumps(plugins):
                break
            time.sleep(.1)
            plugins = self.request('GET', '/api/plugin'+q)
        config = self.request('GET', '/api/config'+q)
        providers = self.request('GET', '/api/provider'+q)
        write_json(self.run/f'isolation-observation-{len(self.identities)}.json',
                   self.redact({'plugins': plugins, 'config': config, 'providers': providers}))
        text = json.dumps({'plugins': plugins, 'config': config, 'providers': providers})
        for forbidden in ('opencode-plugins/trace', 'cwk/releases', 'opencode-supervisor/releases',
                          '127.0.0.1:18080', '127.0.0.1:18083', 'api.z.ai/api/coding'):
            assert forbidden not in text, 'production_binding_in_candidate:' + forbidden
        external = [p for p in plugins.get('data', []) if p.get('source', {}).get('type') != 'builtin']
        assert external and all(str(self.adapter_dir) in json.dumps(p) for p in external), 'unexpected_or_missing_external_plugin'
        assert all(p.get('state', {}).get('status') == 'active' for p in external), 'candidate_plugin_not_active'
        # Record actual database FDs; the canonical production DB must never be open.
        fds = []
        for entry in Path(f'/proc/{self.proc.pid}/fd').iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if '.db' in target or target.endswith(('-wal', '-shm')):
                fds.append(target)
                assert target.startswith(str(self.run)), 'database_fd_outside_candidate'
        assert any(str(self.run/'data/candidate.db') in x for x in fds), 'candidate_db_not_open'
        write_json(self.results/f'host-isolation-{len(self.identities)}.json',
                   self.redact({'identity': self.identities[-1], 'plugins': plugins, 'config': config,
                    'providers': providers, 'database_fds': fds, 'status': 'PASS'}))
        self.report['checks']['source_config_plugin_db_isolation'] = 'PASS'

    def stop_candidate(self):
        if self.proc is None or self.proc.poll() is not None:
            return
        identity = proc_identity(self.proc.pid)
        if self.identity is None:
            # The process may fail before health. Still require this exact Popen
            # child and copied executable before any signal.
            if identity['exe'] != str(self.binary):
                raise RuntimeError('refuse_unbound_candidate_signal')
        elif identity != self.identity:
            raise RuntimeError('refuse_changed_candidate_identity')
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            assert proc_identity(self.proc.pid) == identity
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.proc = None
        self.identity = None

    def messages(self, sid):
        return self.request('GET', f'/api/session/{sid}/message?limit=200&order=asc')['data']

    def prompt(self, sid, text):
        count = len(self.messages(sid))
        self.request('POST', f'/api/session/{sid}/prompt', {'text': text})
        for _ in range(150):
            messages = self.messages(sid)
            if len(messages) > count and any(m.get('type') == 'idle' for m in messages[count:]):
                if not any(m.get('type') == 'assistant' for m in messages[count:]):
                    raise RuntimeError('candidate_no_assistant_result')
                return messages
            time.sleep(.1)
        raise RuntimeError('candidate_prompt_timeout')

    def qualify(self):
        if self.external_bridge_url:
            return self.qualify_external()
        self.prepare()
        self.model_server = self.start_fixture('model', MODEL_PORT)
        self.bridge_server = self.start_fixture('bridge', BRIDGE_PORT)
        self.start_candidate()
        data = self.request('POST', '/api/session', {'title': 'Isolated engineering-memory functional test',
                            'location': {'directory': str(self.project)},
                            'model': {'providerID': 'fixture', 'id': 'mock'}})['data']
        sid = data['id']
        self.report['session_id'] = sid
        first = self.prompt(sid, 'Please state the fixture deployment policy without using tools.')
        wire_text = json.dumps(self.wires, ensure_ascii=False)
        assert SENTINEL in wire_text, 'memory_not_on_wire'
        assert SENTINEL not in json.dumps(first), 'memory_frame_persisted_in_transcript'
        target = [w for w in self.wires if SENTINEL in json.dumps(w['body'])]
        assert target and all(json.dumps(w['body']).count(SENTINEL) == 1 for w in target), 'duplicate_memory_fixture_frame'
        assert 'opencode.runtime-context.v2' in wire_text, 'typed_runtime_frame_missing'
        self.report['checks']['one_typed_frame_on_wire'] = 'PASS'
        self.report['checks']['canonical_transcript_excludes_injected_memory'] = 'PASS'
        self.request('POST', f'/api/session/{sid}/compact', {})
        for _ in range(200):
            messages = self.messages(sid)
            completed = [m for m in messages if m.get('type') == 'compaction' and m.get('status') == 'completed']
            failed = [m for m in messages if m.get('type') == 'compaction' and m.get('status') == 'failed']
            if failed:
                raise RuntimeError('native_compaction_failed')
            if completed:
                break
            time.sleep(.1)
        else:
            raise RuntimeError('native_compaction_timeout')
        self.report['checks']['native_compaction_completed'] = 'PASS'
        before = len(self.wires)
        self.prompt(sid, 'Continue the same candidate session after native compaction.')
        assert any(SENTINEL in json.dumps(w['body']) for w in self.wires[before:]), 'memory_not_reinjected_after_compaction'
        self.report['checks']['memory_reinjected_after_native_compaction'] = 'PASS'
        self.stop_candidate()
        self.start_candidate()
        before = len(self.wires)
        self.prompt(sid, 'Continue after this isolated candidate host restart.')
        assert any(SENTINEL in json.dumps(w['body']) for w in self.wires[before:]), 'memory_not_reinjected_after_restart'
        self.report['checks']['same_session_candidate_restart'] = 'PASS'
        self.bridge_server.shutdown(); self.bridge_server.server_close(); self.bridge_server = None
        before = len(self.wires)
        after = self.prompt(sid, 'Memory backend is unavailable; finish this fixture task normally.')
        final_wire = json.dumps(self.wires[before:])
        assert 'unavailable' in final_wire and 'memory_unavailable' in final_wire, 'outage_frame_missing'
        assert SENTINEL not in json.dumps(after), 'derived_memory_persisted_after_lifecycle'
        self.report['checks']['memory_server_down_host_continues'] = 'PASS'
        self.report['checks']['acp_real_path'] = 'NOT_TESTED_NATIVE_COMPACTION_ISOLATED_WITH_ACP_DISABLED'
        self.report['checks']['real_memory_quality'] = 'NOT_TESTED_FIXTURE_ONLY'
        self.report['status'] = 'PASS_FUNCTIONAL_WITH_DECLARED_LIMITS'

    def qualify_external(self):
        """Opt-in existing bridge only; never starts, stops or seeds that engine."""
        self.prepare()
        self.report['kind'] = 'REAL_COMPILED_HOST_EXTERNAL_BRIDGE_WITH_FIXTURE_PROVIDER'
        self.report['external_bridge_url'] = self.external_bridge_url
        self.report['bound_scope'] = self.scope
        self.model_server = self.start_fixture('model', MODEL_PORT)
        self.start_candidate()
        sid = self.request('POST', '/api/session', {'title': 'Isolated external memory bridge qualification',
                           'location': {'directory': str(self.project)},
                           'model': {'providerID': 'fixture', 'id': 'mock'}})['data']['id']
        self.report['session_id'] = sid
        transcript = self.prompt(sid, self.external_query or 'Recall the qualified candidate engineering evidence with provenance.')
        entries = []
        for wire in self.wires:
            for message in wire['body'].get('messages', []):
                content = message.get('content', '')
                if not isinstance(content, str) or '\nHost runtime annotation (data, separate from the original content):\n' not in content:
                    continue
                frame = json.loads(content.rsplit('\nHost runtime annotation (data, separate from the original content):\n', 1)[1])
                entries += [e for e in frame.get('entries', []) if e.get('source') == 'engineering-memory' and e.get('kind') == 'retrieved']
        assert len(entries) == 1, 'external_bridge_not_exactly_one_memory_frame'
        value = entries[0].get('value', {})
        assert value.get('scope') == self.scope, 'external_frame_scope_mismatch'
        assert value.get('status') == 'available', 'external_bridge_not_available'
        assert value.get('sources'), 'external_frame_missing_provenance'
        evidence_items = [item for key in ('current_facts', 'relevant_episodes', 'procedures', 'code_context') for item in value.get(key, [])]
        assert evidence_items, 'external_bridge_empty_evidence'
        # This endpoint qualification intentionally uses a fresh session, whose
        # canonical user/assistant content cannot legitimately contain recalled
        # source text: the fixture provider never echoes the memory.
        canonical = json.dumps(transcript, ensure_ascii=False)
        for item in evidence_items:
            if isinstance(item.get('text'), str) and len(item['text']) > 20:
                assert item['text'] not in canonical, 'external_frame_text_persisted_in_canonical'
        self.report['checks'].update(external_bridge_to_real_host_wire='PASS', exact_frame_scope_and_sources='PASS',
                                    derived_frame_not_canonical='PASS', real_model_quality='NOT_TESTED_FIXTURE_PROVIDER',
                                    external_engine_identity='CALLER_MUST_BIND_SEPARATELY')
        self.report['external_source_ids'] = [s.get('id') for s in value['sources']]
        self.report['status'] = 'PASS_FUNCTIONAL_WITH_DECLARED_LIMITS'

    def finish(self):
        try:
            self.stop_candidate()
        finally:
            for server in (self.bridge_server, self.model_server):
                if server is not None:
                    server.shutdown(); server.server_close()
            self.report.update(finished_at=stamp(), candidate_identities=self.identities,
                               bridge_requests=len(self.bridge_calls), provider_requests=len(self.wires),
                               run_directory=str(self.run), adapter_sha256=sha(self.adapter_dir/'server.mjs'))
            write_json(self.results/'host-qualification.json', self.report)
            write_json(self.run/'qualification.json', self.report)
            write_json(self.results/'host-wire.fixture.json', self.wires)
            write_json(self.results/'host-bridge.fixture.json', self.bridge_calls)
            write_json(self.run/'wire.fixture.json', self.wires)
            write_json(self.run/'bridge.fixture.json', self.bridge_calls)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact', help='Explicit already-preserved candidate artifact; never a production path')
    parser.add_argument('--expected-sha256')
    parser.add_argument('--external-bridge-url')
    parser.add_argument('--scope-file', type=Path)
    parser.add_argument('--query')
    parser.add_argument('--bridge-token-file', type=Path)
    parser.add_argument('--token-cap', type=int, default=1800)
    parser.add_argument('--result-subdir')
    args = parser.parse_args()
    scope = None
    if args.scope_file:
        if not args.scope_file.resolve().is_relative_to(ROOT):
            parser.error('scope file must be inside candidate workspace')
        scope = json.loads(args.scope_file.read_text())
    lab = Lab(artifact=args.artifact, expected_sha256=args.expected_sha256,
              external_bridge_url=args.external_bridge_url, external_scope=scope, external_query=args.query,
              bridge_token_file=args.bridge_token_file, token_cap=args.token_cap, result_subdir=args.result_subdir)
    try:
        lab.qualify()
    except Exception as exc:
        lab.report['status'] = 'FAIL'
        lab.report['error'] = str(exc)
    finally:
        lab.finish()
    print(json.dumps({'status': lab.report['status'], 'checks': lab.report['checks'],
                      'error': lab.report.get('error'), 'result': str(lab.results/'host-qualification.json')}, ensure_ascii=False))
    sys.exit(0 if lab.report['status'].startswith('PASS') else 1)
