#!/usr/bin/env python3
"""Real isolated compiled host: manual memory tool and native ACP tool lifecycle.

The only tool side effects are candidate recall reads and candidate ACP storage.
Fixture tool arguments are derived from real host ACP catalog results.
"""
import json
import argparse
from pathlib import Path
import sys

from lifecyclelib import Lab, ROOT, MODEL_PORT, BRIDGE_PORT, SENTINEL, sha, stamp, write_json


class ToolLab(Lab):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.results = ROOT/'results/host-tools'
        self.results.mkdir(exist_ok=True)
        self.phase, self.step, self.tool_observations = 'seed', 0, []
        self.block_ref = None
        self.report['kind'] = 'REAL_COMPILED_HOST_MANUAL_RECALL_AND_ACP_WITH_FIXTURE_MODEL'

    def prepare(self):
        super().prepare()
        path = self.config/'opencode.json'
        config = json.loads(path.read_text())
        config['plugins'][0]['options']['autoRecall'] = False
        config['permissions'].append({'action': 'engineering_memory_recall', 'resource': '*', 'effect': 'allow'})
        config['compaction']['acp']['main'] = True
        write_json(path, config)
        isolation = json.loads((self.results/'host-source-isolation.json').read_text())
        isolation['config_sha256'] = sha(path)
        isolation['additional_candidate_settings'] = {'manual_recall_permission': True, 'auto_recall': False,
                                                      'native_acp_main': True, 'production_acp': 'UNTOUCHED'}
        write_json(self.results/'host-source-isolation.json', isolation)

    def latest_tool(self, body):
        item = next((m for m in reversed(body['messages']) if m['role'] == 'tool'), None)
        if item is None:
            raise RuntimeError('fixture_expected_real_tool_result')
        value = item.get('content')
        if isinstance(value, list):
            value = '\n'.join(p.get('text', '') for p in value)
        self.tool_observations.append({'phase': self.phase, 'step': self.step, 'content': value})
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            # Additional historical-data annotations can follow the JSON result.
            return json.JSONDecoder().raw_decode(value)[0]

    def model_reply(self, body):
        self.step += 1
        def call(name, arguments):
            available = [t.get('function', {}).get('name') for t in body.get('tools', [])]
            if name not in available:
                raise RuntimeError('fixture_tool_not_advertised:' + name)
            return {'call': {'id': f'call_fixture_{self.phase}_{self.step}', 'name': name, 'arguments': arguments}}
        if self.phase == 'manual':
            if self.step == 1:
                return call('engineering_memory_recall', {'query': 'candidate deployment policy', 'budget': 1800})
            result = self.latest_tool(body)
            # Native host validates plugin output against its declared object schema.
            if 'available' not in json.dumps(result) or SENTINEL not in json.dumps(result):
                raise RuntimeError('manual_recall_result_not_available')
            return {'text': 'MANUAL_RECALL_DONE: fixture tool completed.'}
        if self.phase == 'compress':
            if self.step == 1:
                return call('acp_status', {})
            if self.step == 2:
                catalog = self.latest_tool(body)
                rows = [r for r in catalog.get('rows', []) if r.get('kind') == 'message' and not r.get('protected')]
                if not rows:
                    raise RuntimeError('no_closed_acp_range')
                self.report['acp_catalog'] = {'closed_rows': len(rows), 'owner': catalog.get('owner'),
                                              'before_bytes': catalog.get('before_bytes')}
                return call('compress', {'start': rows[0]['ref'], 'end': rows[0]['ref'],
                                        'summary': 'Candidate fixture policy preserved; production remains read-only.'})
            if self.step == 3:
                result = self.latest_tool(body)
                self.block_ref = result.get('blocks', [None])[0]
                if not self.block_ref:
                    raise RuntimeError('acp_compress_has_no_block')
                return call('acp_status', {})
            catalog = self.latest_tool(body)
            rows = [r for r in catalog.get('rows', []) if r.get('kind') == 'block']
            if not rows:
                raise RuntimeError('acp_block_not_active_after_commit')
            # Block IDs returned by compress are raw; use the actual catalog ref.
            self.block_ref = rows[0]['ref']
            self.report['acp_after'] = {'active_blocks': len(rows), 'before_bytes': catalog.get('before_bytes'),
                                        'after_bytes': catalog.get('after_bytes')}
            return {'text': 'ACP_COMPRESS_DONE: fixture historical block committed.'}
        if self.phase == 'recover':
            if self.step == 1:
                return call('decompress', {'ref': self.block_ref, 'max_bytes': 12000})
            result = self.latest_tool(body)
            if 'ACP_ORIGINAL_FIXTURE_20261007' not in json.dumps(result):
                raise RuntimeError('acp_exact_original_missing')
            return {'text': 'ACP_RECOVERY_DONE: fixture original recovered.'}
        return {'text': 'ACP_ORIGINAL_FIXTURE_20261007. ' +
                       'Fixture prior exchange acknowledged. Production remains read-only. ' * 48}

    def run_phase(self, sid, phase, prompt):
        self.phase, self.step = phase, 0
        return self.prompt(sid, prompt)

    def qualify(self):
        self.prepare()
        self.model_server = self.start_fixture('model', MODEL_PORT)
        self.bridge_server = self.start_fixture('bridge', BRIDGE_PORT)
        self.start_candidate()
        sid = self.request('POST', '/api/session', {'title': 'Isolated manual recall and ACP qualification',
                         'location': {'directory': str(self.project)},
                         'metadata': {'opencode.interactive': {'client': 'run'}},
                         'model': {'providerID': 'fixture', 'id': 'mock'}})['data']['id']
        self.report['session_id'] = sid
        self.run_phase(sid, 'seed', 'ACP_ORIGINAL_FIXTURE_20261007. ' +
                       ('Candidate deployment requires qualification and explicit production authorization. ' * 32))
        self.run_phase(sid, 'manual', 'Use engineering_memory_recall once for the candidate policy.')
        self.report['checks']['manual_memory_tool_real_host'] = 'PASS'
        self.run_phase(sid, 'compress', 'Qualify compression of the oldest closed fixture message with ACP.')
        self.report['checks']['acp_compress_real_host'] = 'PASS'
        self.stop_candidate()
        self.start_candidate()
        after = self.run_phase(sid, 'recover', 'Recover the fixture historical block after candidate host restart.')
        self.report['checks']['acp_decompress_exact_original_after_restart'] = 'PASS'
        self.report['checks']['acp_canonical_original_retained'] = (
            'PASS' if any(m.get('type') == 'user' and 'ACP_ORIGINAL_FIXTURE_20261007' in m.get('text', '') for m in after)
            else 'FAIL')
        assert self.report['checks']['acp_canonical_original_retained'] == 'PASS'
        self.report['checks']['real_model_summary_quality'] = 'NOT_TESTED_SCRIPTED_TOOL_ARGUMENTS'
        self.report['checks']['automatic_acp_pressure'] = 'NOT_TESTED_BOUNDED_MANUAL_ACP_ONLY'
        self.report['status'] = 'PASS_FUNCTIONAL_WITH_DECLARED_LIMITS'

    def finish(self):
        super().finish()
        write_json(self.results/'host-tool-observations.fixture.json', self.tool_observations)
        write_json(self.run/'tool-observations.fixture.json', self.tool_observations)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact')
    parser.add_argument('--expected-sha256')
    args = parser.parse_args()
    lab = ToolLab(artifact=args.artifact, expected_sha256=args.expected_sha256)
    try:
        lab.qualify()
    except Exception as exc:
        lab.report.update(status='FAIL', error=str(exc))
    finally:
        lab.finish()
    print(json.dumps({'status': lab.report['status'], 'checks': lab.report['checks'],
                      'error': lab.report.get('error'), 'result': str(lab.results/'host-qualification.json')}, ensure_ascii=False))
    sys.exit(0 if lab.report['status'].startswith('PASS') else 1)
