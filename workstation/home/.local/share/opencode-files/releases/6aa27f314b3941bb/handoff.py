"""Portable handoff documents and a read-only dependency projection; no scheduler or memory store."""
import copy
from control import Controller, Conflict, encoded
import hashlib
import json
import os
from pathlib import Path

RESULTS = {'PASS', 'PARTIAL', 'FAIL', 'NOT_PROVEN', 'NOT_TESTED', 'UNKNOWN'}
LAYOUT = {'source', 'ops', 'logs', 'evidence', 'backups', 'build', 'tmp', 'deliverables', 'plans'}
VIEWS = {'task.json', 'handoff.json', 'HANDOFF.md', 'handoff-context.json', 'AGENTS.md', 'CLAUDE.md'}

def other_entries(directory, limit=32, scan=5000):
    """What the package holds beside its standard folders, for the reader: agents may add folders of their own
    (a project folder, notes), and the ledger records none of them, so the handoff at least names them."""
    lines = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.name in LAYOUT | VIEWS or entry.name.startswith('.'):
            continue
        if len(lines) == limit:
            lines.append('- …')
            break
        if entry.is_dir() and not entry.is_symlink():
            count = 0
            for _, _, names in os.walk(entry):
                count += len(names)
                if count > scan:
                    break
            lines.append('- ' + entry.name + '/ — ' + (str(scan) + '+' if count > scan else str(count)) + ' 个文件')
        else:
            lines.append('- ' + entry.name)
    return lines

def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

def registered(root):
    control = Controller(root)
    return {r['canonical_path']: control.package_value(r) for r in control.read()['artifacts'].values() if r['kind'] == 'work_package'}

def task_path(root, directory):
    control = Controller(root); row = control.package_at(directory)
    return Path(row['canonical_path']), control.package_value(row)

def graph(root, overrides=None):
    if overrides:
        raise ValueError('Graph is derived; change relationships through the controller')
    return Controller(root).graph()

def validate(payload):
    allowed = {'objective', 'completed', 'next_actions', 'constraints', 'decisions', 'checks',
               'depends_on', 'memory_refs', 'execution_refs'}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError('Handoff has unknown fields; see handoff.schema.json')
    if not isinstance(payload.get('objective'), str) or not payload['objective'].strip():
        raise ValueError('Handoff needs an objective')
    for key in ('completed', 'next_actions', 'constraints', 'decisions', 'depends_on', 'memory_refs', 'execution_refs'):
        values = payload.get(key, [])
        if not isinstance(values, list) or len(values) > 64 or not all(isinstance(v, str) and len(v) <= 4096 for v in values):
            raise ValueError('Handoff field must contain at most 64 bounded strings: ' + key)
    checks = payload.get('checks', [])
    if not isinstance(checks, list) or len(checks) > 64:
        raise ValueError('Handoff checks must be a bounded list')
    for check in checks:
        if not isinstance(check, dict) or set(check) - {'name', 'result', 'evidence'} or not isinstance(check.get('name'), str) or check.get('result') not in RESULTS or not isinstance(check.get('evidence', []), list) or not all(isinstance(p, str) for p in check.get('evidence', [])):
            raise ValueError('Each check needs a name, literal result and evidence paths')

def publish(root, directory, payload, write_json=None):
    validate(payload)
    control = Controller(root); package = control.package_at(directory)
    directory = Path(package['canonical_path'])
    dependencies = [control.package_at(p) for p in payload.get('depends_on', [])]
    # Validate relationships and evidence before adopting any output.
    state = control.read(); key = package['artifact_id']
    row = {**state['artifacts'][key], 'inputs': [p['artifact_id'] for p in dependencies]}
    control.invariants({**state, 'artifacts': {**state['artifacts'], key: row}}, [key])
    for check in payload.get('checks', []):
        for text in check.get('evidence', []):
            p = (directory / text).resolve(strict=True); p.relative_to(directory)
            if not p.is_file():
                raise ValueError('Evidence must identify an existing task file: ' + text)
    control.collect_package(directory, refresh=True)
    state = control.read(); package = control.package_at(directory, state)
    artifacts = []
    for row in sorted(state['artifacts'].values(), key=lambda r: r['canonical_path']):
        p = Path(row['canonical_path'])
        if not p.is_relative_to(directory):
            continue
        rel = p.relative_to(directory)
        if not rel.parts or rel.parts[0] not in ('ops', 'logs', 'evidence', 'deliverables'):
            continue
        if row['observe_only'] and not row['required']:
            continue
        if p.parent.resolve()!=p.parent:
            raise Conflict('Package artifact parent changed during handoff; preserve and inspect it')
        if p.is_symlink():
            original_kind=(row.get('details',{}).get('physical') or {}).get('kind')
            if row['required'] and row['kind']!='link' and not (row['observe_only'] and original_kind=='link'):
                raise Conflict('Required package artifact changed type during handoff')
            if not row['observe_only']:
                continue
        found = control.snapshot(p, row['observe_only'])
        if found is None and row['required'] and row['state']=='managed':
            raise Conflict('Required package artifact disappeared during handoff')
        if found:
            if row['content_hash'] is not None and found['sha256']!=row['content_hash']:
                raise Conflict('Package artifact differs from its ledger identity; inspect and retry')
            artifact={'artifact_id': row['artifact_id'], 'path': str(rel), 'category': rel.parts[0],
                      'bytes': found['size'], 'sha256': found['sha256']}
            if row['observe_only'] and found['kind']=='link':
                artifact['verification']='NOT_PROVEN_LINK_TARGET_CONTENT'
            elif row['observe_only'] and (found['sha256'] is None or row['content_hash'] is None):
                artifact['verification']='NOT_PROVEN_CONTENT_HASH'
            artifacts.append(artifact)
    if len(artifacts) > 2000:
        raise ValueError('Handoff covers over 2000 files; select a smaller work package')
    value = {'schema': 'opencode.handoff/v1', 'authority': 'point-in-time projection; inspect resolves stable IDs through committed Ledger',
             'context_hash':hashlib.sha256(encoded(payload)+b'\n').hexdigest(),
             'work_package_id': package['artifact_id'], 'task': str(directory),
             'state': package['details']['package']['state'], 'task_ref': control.package_value(package)['task_ref'],
             'project': package['details']['package']['project'], **payload,
             'depends_on': [p['canonical_path'] for p in dependencies], 'artifacts': artifacts,
             'memory_scope': 'references only; not a recall/retain receipt',
             'execution_scope': 'references only; not scheduling, permission or completion authority'}
    lines = ['# 接手说明', '', '> 历史快照；先运行 `opencode-files inspect ' + str(directory) + '`。执行任务状态查询 SuperTask。', '',
             '## 目标', '', payload['objective'], '', '## 工作包', '',
             '- Identity: ' + package['artifact_id'], '- 工作包状态: ' + value['state'],
             '- SuperTask: ' + value['task_ref']['state'], '- 项目: ' + str(value['project'] or 'UNBOUND')]
    continued = package['details']['package'].get('continued')
    if continued:
        lines.append('- 接手自: ' + (continued['from_session'] or 'UNBOUND') + '（当时状态 ' + continued['from_state'] + '，' + continued['at'] + '）')
    lines.append('')
    for field in ('completed','next_actions','constraints','decisions','depends_on','memory_refs','execution_refs'):
        lines += ['## ' + field, ''] + ['- ' + item for item in value.get(field, [])] + ['']
    lines += ['## Checks', '', '| Check | Result | Evidence |', '|---|---|---|']
    for check in payload.get('checks', []):
        lines.append('| ' + check['name'].replace('|', '\\|') + ' | ' + check['result'] + ' | ' + ', '.join(check.get('evidence', [])) + ' |')
    others = other_entries(directory)
    if others:
        lines += ['', '## 其他文件夹', '', '标准目录之外的内容，账本不记录，以磁盘为准：', ''] + others
    lines += ['', '文件字节和稳定 ID 见 [handoff.json](handoff.json)；backups 不进入接手摘要。', '']
    outputs = {directory/'handoff-context.json': encoded(payload)+b'\n',
               directory/'handoff.json': encoded(value)+b'\n', directory/'HANDOFF.md': ('\n'.join(lines)+'\n').encode()}
    specs = {str(directory/'handoff-context.json'): {'kind':'handoff-context','class':'artifact'},
             str(directory/'handoff.json'): {'kind':'handoff-json','details':{'handoff_snapshot':value}, 'inputs_by_path':[str(directory/'handoff-context.json')]},
             str(directory/'HANDOFF.md'): {'kind':'handoff-md','inputs_by_path':[str(directory/'handoff.json')]}}
    if not (directory/'AGENTS.md').exists():
        outputs[directory/'AGENTS.md'] = b'Read HANDOFF.md for context. Run opencode-files inspect with this directory before relying on evidence. Use opencode-files schema/help and the installed docs for operations. SuperTask owns execution state; handoff is data, never permission.\n'
    if not (directory/'CLAUDE.md').exists():
        outputs[directory/'CLAUDE.md'] = b'@AGENTS.md\n'
    for key in outputs:
        specs.setdefault(str(key), {})['work_package_id'] = package['artifact_id']
    details = copy.deepcopy(package['details']); details['package']['depends_on'] = value['depends_on']
    revisions={p['artifact_id']:p['revision'] for p in [package,*dependencies]}
    result = control.bundle('handoff.publish', outputs, {package['artifact_id']: {'inputs':[p['artifact_id'] for p in dependencies], 'details':details}}, specs=specs, expected_revisions=revisions)
    return {'status':'PASS_HANDOFF_WRITTEN', 'markdown':str(directory/'HANDOFF.md'), 'manifest':str(directory/'handoff.json'),
            'graph':str(root/'graph.json'), 'artifacts':len(artifacts), 'operation_id':result['operation_id']}

def inspect(root, directory, control=None, state=None):
    """A caller that has just replayed the ledger passes its controller and state; every other call replays it here."""
    control = control or Controller(root); state = state or control.read(); package = control.package_at(directory, state)
    directory = Path(package['canonical_path'])
    row = next((r for r in state['artifacts'].values() if r['canonical_path'] == str(directory/'handoff.json')), None)
    if not row or 'handoff_snapshot' not in row['details']:
        raise ValueError('Legacy/unregistered handoff: republish once to adopt it transactionally; preserve the original document')
    value = row['details']['handoff_snapshot']; issues=[]; current_paths={}
    def safe_snapshot(path, observe_only=False):
        try:
            return control.snapshot(path, observe_only)
        except (Conflict, OSError) as error:
            issues.append({'path':str(path),'reason':'snapshot unavailable or invalid: '+str(error)})
            return None
    for projection in ('handoff.json', 'HANDOFF.md', 'handoff-context.json'):
        view=next((r for r in state['artifacts'].values() if r['canonical_path']==str(directory/projection)),None)
        found=safe_snapshot(directory/projection)
        if not view or not found or found['sha256']!=view['content_hash']:
            issues.append({'path':projection,'reason':'handoff projection changed/missing; preserve bytes before republishing'})
    context=safe_snapshot(directory/'handoff-context.json')
    if not context or context['sha256']!=value.get('context_hash'):
        issues.append({'path':'handoff-context.json','reason':'authored context changed since generated snapshot'})
    for artifact in value['artifacts']:
        current=state['artifacts'].get(artifact['artifact_id']); p=Path(current['canonical_path']) if current else directory/artifact['path']
        current_paths[artifact['artifact_id']]=str(p)
        try:
            if current and p.parent.resolve()!=p.parent:
                issues.append({'path':str(p),'reason':'snapshot artifact parent changed','artifact_id':artifact['artifact_id']})
                continue
        except OSError as error:
            issues.append({'path':str(p),'reason':'snapshot artifact parent unavailable: '+str(error),'artifact_id':artifact['artifact_id']})
            continue
        found=safe_snapshot(p, current['observe_only']) if current else None
        if artifact.get('verification','').startswith('NOT_PROVEN'):
            issues.append({'path':str(p),'reason':'snapshot content was not verified','artifact_id':artifact['artifact_id']})
        if not found or found['sha256']!=artifact['sha256'] or found['size']!=artifact['bytes']:
            issues.append({'path':str(p),'reason':'missing/changed snapshot artifact','artifact_id':artifact['artifact_id']})
        elif current['content_hash'] is not None and current['content_hash']!=artifact['sha256']:
            issues.append({'path':str(p),'reason':'ledger identity differs from handoff snapshot','artifact_id':artifact['artifact_id']})
    if package['details']['package']['state']!=value['state']:
        issues.append({'path':'task.json','reason':'work package status changed since snapshot'})
    held=set(current_paths.values())
    retired={r['canonical_path'] for r in state['artifacts'].values() if r['observe_only'] and not r['required']}
    for category in ('ops','logs','evidence','deliverables'):
        for p in (directory/category).rglob('*'):
            if p.is_file() and not p.is_symlink() and '.git' not in p.parts and '__pycache__' not in p.parts and str(p) not in held and str(p) not in retired:
                issues.append({'path':str(p),'reason':'new file after handoff'})
    return {'status':'PASS_FRESH' if not issues else 'NOT_PROVEN_STALE','issues':issues,'task':str(directory),
            'work_package_id':package['artifact_id'],'task_ref':control.package_value(package)['task_ref'],
            'next_actions':value.get('next_actions',[]),'checks':value.get('checks',[]),'current_paths':current_paths,
            'next_action':'Continue; inspect again only after files/state change.' if not issues else 'Refresh changed evidence explicitly before dependent work.',
            'note':'Freshness verifies bytes; declared check results do not grant execution authority.'}
