#!/usr/bin/env -S python3 -B
"""OpenCode's local bookshelf. Metadata only; never reads document contents into its index."""
import argparse
import fcntl
from collections import Counter
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import handoff
from control import Controller, Conflict, atomic_json, encoded, facts

CATEGORIES = {
    'projects': '01 项目与源码', 'tools': '02 工具与环境', 'records': '03 操作与验收记录',
    'backups': '04 备份与回滚', 'deliverables': '05 交付产物', 'review': '06 用户目录与待确认',
}
PARTS = {'source': '源码', 'ops': '操作脚本', 'logs': '运行日志', 'evidence': '验收证据',
         'backups': '私有备份', 'build': '构建副产物', 'deliverables': '交付产物', 'tmp': '临时文件'}
OWNED = re.compile(r'^(?:opencode-|oc-audit-|agent-memory-|deepresearch-|document-research-|memory-repair-|'
                   r'vision-(?:framework|node)-|mcp-plugin-|utp-|qwen-flash-|tencent-memory-)')
DATE = re.compile(r'20\d{6}|20\d\d-\d\d-\d\d')
REASONS = {'code/config reference': '脚本或配置仍有引用', 'symlink dependency': '链接依赖',
           'live process or open file': '运行中或文件已打开', 'existing symlink': '既有链接',
           'Git repository/worktree': 'Git 仓库或工作树', 'modified within 24 hours': '近24小时有修改',
           'source, recent content, database or dependency material: stable path retained': '源码、数据库、依赖或近期文件，原位保留',
           'user project/environment: location retained': '用户目录，保留原位', 'classified archive': '已迁入分类归档'}

def readable(reasons):
    return '；'.join(REASONS.get(r, r) for r in reasons) or '已索引'

def now():
    return datetime.now(timezone.utc).isoformat()

def write_json(path, value):
    atomic_json(path, value)

def fingerprint(path, tree=False):
    s = path.lstat()
    result = {'device': s.st_dev, 'inode': s.st_ino, 'mode': s.st_mode,
              'size': s.st_size, 'mtime_ns': s.st_mtime_ns}
    if stat.S_ISREG(s.st_mode):
        with path.open('rb') as stream:
            result['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    if tree and stat.S_ISDIR(s.st_mode):
        digest = hashlib.sha256()
        for p in sorted(path.rglob('*')):
            digest.update(json.dumps([str(p.relative_to(path)), fingerprint(p)], sort_keys=True).encode())
        result['tree_sha256'] = digest.hexdigest()
    return result

def classify(path):
    n = path.name.lower()
    if 'backup' in n or 'rollback' in n or n in ('backups', 'before') or path.suffix == '.blend1':
        return 'backups'
    if path.is_file() and path.suffix.lower() in ('.pdf', '.png', '.blend', '.zip'):
        return 'deliverables'
    if path.is_file() and path.suffix.lower() in ('.md', '.log', '.jsonl'):
        return 'records'
    if n in ('opencode', 'opencode-canonical', 'opencode-setup', 'src') or (path / '.git').exists():
        return 'projects'
    if n in ('reports', 'research_notes', 'evidence', 'audit') or OWNED.match(n):
        return 'records'
    if n in ('scripts', 'supertask', 'code-intelligence', 'comfyui', 'nvidia-dense-runtime',
             'local-inference-production', 'nuclei-templates', 'p2p-stable', 'strata-bench'):
        return 'tools'
    return 'review'

def references(home):
    """Find executable/config references, symlinks and live processes. Never return matching lines."""
    refs = {}
    def add(name, reason):
        if name and not name.startswith('.'):
            refs.setdefault(name, set()).add(reason)
    pattern = re.compile(re.escape(str(home)) + r'/([^/\s"\'<>;:(){}\[\],`]+)')
    roots = [home / '.config', home / '.local/bin',
             home / 'scripts', home / 'opencode', home / 'opencode-setup']
    # Inspect entrypoints and operation scripts, not every historical checkout/browser cache.
    # Directories containing executable material are held independently below.
    roots = [p for p in roots if p.name not in ('opencode', 'opencode-setup')]
    roots += [root for root in (home / 'opencode/manifest.json', home / 'opencode-setup/manifest') if root.exists()]
    for p in home.iterdir():
        if not p.name.startswith('.') and p.is_dir() and OWNED.match(p.name) and not p.is_symlink():
            roots += [f for f in p.iterdir() if f.is_file() and f.suffix in ('.py', '.sh', '.js', '.json')]
            if (p / 'ops').is_dir():
                roots.append(p / 'ops')
    roots = list(dict.fromkeys(str(p) for p in roots if p.exists()))
    command = ['rg', '--hidden', '--no-ignore', '-l', '--max-filesize', '2M']
    for ext in ('py', 'sh', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'json', 'jsonc', 'service', 'timer', 'path', 'toml'):
        command += ['-g', '*.' + ext]
    for folder in ('node_modules', '.git', '.cache', 'cache', 'evidence', 'logs', 'backups', 'preimage', '.build'):
        command += ['-g', '!**/' + folder + '/**']
    command += ['-g', '!**/opencode/catalog.json', '-g', '!**/opencode/archive/**',
                '-g', '!**/opencode/shelf/**']
    for folder in ('google-chrome', 'chromium', 'BraveSoftware', 'Cache', 'CachedData', 'Service Worker'):
        command += ['-g', '!**/' + folder + '/**']
    command += [re.escape(str(home)) + r'/[^/\s"\x27<>;:(){}\[\],`]+', *roots]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if result.returncode not in (0, 1):
        raise RuntimeError('Reference scan incomplete; no relocation allowed: ' + result.stderr.splitlines()[0][:240])
    for filename in result.stdout.splitlines():
        for match in pattern.finditer(Path(filename).read_text(encoding='utf8', errors='replace')):
            add(match[1], 'code/config reference')
    # Resolve all links in the maintenance and runtime entrypoints, including external dependency links.
    link_roots = [home / 'opencode', home / '.local/bin', home / '.config/opencode']
    if (home / '.local/share').exists():
        link_roots += [p for p in (home / '.local/share').iterdir() if re.match(r'^(?:opencode|cwk|engmem|engineering-memory|code-intelligence|utp)', p.name)]
    for root in link_roots:
        if not root.exists():
            continue
        for directory, dirs, files in os.walk(root, followlinks=False):
            if Path(directory) == home / 'opencode':
                dirs[:] = [n for n in dirs if n not in ('shelf', 'archive')]
            for name in dirs + files:
                p = Path(directory) / name
                if p.is_symlink():
                    for match in pattern.finditer(str(p.resolve())):
                        add(match[1], 'symlink dependency')
            dirs[:] = [n for n in dirs if n not in ('.git', '.cache', 'cache', 'logs', 'evidence')]
            if len(Path(directory).relative_to(root).parts) >= 3:
                dirs[:] = []
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            values = [os.readlink(process / n) for n in ('cwd', 'exe')]
            values.append((process / 'cmdline').read_bytes().replace(b'\0', b' ').decode('utf8', 'replace'))
            for fd in (process / 'fd').iterdir():
                try:
                    values.append(os.readlink(fd))
                except OSError:
                    pass
            for value in values:
                for match in pattern.finditer(value):
                    add(match[1], 'live process or open file')
        except (OSError, PermissionError):
            continue
    return refs

def has_git(path):
    if not path.is_dir():
        return False
    for directory, dirs, files in os.walk(path, followlinks=False):
        if '.git' in dirs or '.git' in files:
            return True
        dirs[:] = [n for n in dirs if n not in ('node_modules', 'build', 'evidence', 'preimage', 'backups')]
        if len(Path(directory).relative_to(path).parts) >= 3:
            dirs[:] = []
    return False

def artifact_directory(path):
    """Only relocate report-only folders. Sources/dependencies keep stable absolute paths."""
    if not path.is_dir():
        return True
    count = 0
    for directory, dirs, names in os.walk(path, followlinks=False):
        if '.git' in dirs or '.git' in names or 'node_modules' in dirs:
            return False
        for name in dirs + names:
            p = Path(directory) / name
            if p.is_symlink():
                return False
        for name in names:
            p = Path(directory) / name
            count += 1
            if count > 10000 or p.suffix.lower() in ('.py', '.sh', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.so', '.db', '.sqlite', '.sqlite3') or p.stat().st_mode & 0o111 or time_recent(p):
                return False
    return True

def time_recent(path):
    return datetime.now().timestamp() - path.lstat().st_mtime < 86400

def inventory(home, root, scan_refs=True):
    refs = references(home) if scan_refs else {}
    rows = []
    for p in sorted(home.iterdir()):
        if p.name.startswith('.'):
            continue
        owned = bool(OWNED.match(p.name) or re.match(r'^(?:architecture-|deepresearch-).*\.md$', p.name)
                     or re.match(r'^ucla-fds-.*\.png$', p.name)
                     or re.match(r'^(?:input-method-.*backup-|kingdom-).*20\d{6}', p.name))
        reasons = sorted(refs.get(p.name, []))
        if p.is_symlink():
            reasons.append('existing symlink')
        if (p / '.git').exists() or (owned and has_git(p)):
            reasons.append('Git repository/worktree')
        if owned and not artifact_directory(p):
            reasons.append('source, recent content, database or dependency material: stable path retained')
        if not owned:
            reasons.append('user project/environment: location retained')
        if datetime.now().timestamp() - p.lstat().st_mtime < 86400:
            reasons.append('modified within 24 hours')
        category = classify(p)
        rows.append({'name': p.name, 'path': str(p), 'category': category,
                     'kind': 'symlink' if p.is_symlink() else 'directory' if p.is_dir() else 'file',
                     'owned_candidate': owned, 'hold': reasons,
                     'movable': owned and not reasons and p != root,
                     'identity': fingerprint(p, tree=owned and not reasons and p.is_dir())})
    return rows

def catalog(home, root, rows=None):
    rows = rows if rows is not None else inventory(home, root)
    # Existing classified archive entries are still indexed after relocation.
    for category in CATEGORIES:
        target = root / 'archive' / category
        if target.is_dir():
            for p in sorted(target.iterdir()):
                rows.append({'name': p.name, 'path': str(p), 'category': category,
                             'kind': 'directory' if p.is_dir() else 'file', 'hold': ['classified archive'],
                             'movable': False, 'owned_candidate': True})
    shelf = root / 'shelf'
    shelf.mkdir(exist_ok=True)
    lines = ['# OpenCode 文件书架', '', '按用途查找；链接指向真实位置。标记“原位保留”的目录仍有引用、Git 或近期操作。', '',
             '[当前任务](../work/) · [交付产物](../deliverables/) · [维护入口](../README.md)', '']
    for category, label in CATEGORIES.items():
        folder = shelf / category
        folder.mkdir(exist_ok=True)
        expected = set()
        lines += ['## ' + label, '', '| 名称 | 位置 / 保留原因 |', '|---|---|']
        for row in (r for r in rows if r['category'] == category):
            target = Path(row['path'])
            if target == root:
                continue
            link = folder / row['name']
            expected.add(link.name)
            if link.is_symlink() and os.readlink(link) != str(target):
                link.unlink()
            if not link.exists() and not link.is_symlink():
                link.symlink_to(target, target_is_directory=target.is_dir())
            reason = readable(row['hold'])
            lines.append(f'| [{row["name"]}]({category}/{row["name"]}) | {reason} |')
        for p in folder.iterdir():
            if p.is_symlink() and p.name not in expected:
                p.unlink()
        lines.append('')
    (shelf / 'README.md').write_text('\n'.join(lines), encoding='utf8')
    write_json(root / 'catalog.json', {'schema': 'opencode.files/v1', 'updated': now(), 'entries': rows})
    # Portable, searchable local page: no server, network dependency or document contents.
    cards = []
    for category, label in CATEGORIES.items():
        count = sum(1 for r in rows if r['category'] == category and Path(r['path']) != root)
        cards.append('<section><h2>' + label + '<span>' + str(count) + '</span></h2><ul>')
        for r in (r for r in rows if r['category'] == category and Path(r['path']) != root):
            target = Path(r['path']).as_uri()
            cards.append('<li><a href="' + html.escape(target, quote=True) + '">' + html.escape(r['name'])
                         + '</a><small>' + html.escape(readable(r['hold'])) + '</small></li>')
        cards.append('</ul></section>')
    (root / '书架.html').write_text('''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>OpenCode 文件书架</title>
<style>body{background:#101413;color:#e5e9e6;font:16px system-ui;max-width:1300px;margin:32px auto;padding:0 24px}h1{font-size:36px;margin-bottom:14px}p,small{color:#a5b5aa}a{color:#bce5c8;text-decoration:none;overflow-wrap:anywhere}input{background:#202923;color:white;border:1px solid #52695a;padding:12px;width:min(90%,500px);border-radius:8px}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:20px;margin-top:20px}section{background:#19211b;padding:20px;border-radius:12px;height:325px;display:flex;flex-direction:column;min-width:0}h2{color:#d1be91;font-size:21px;margin:0 0 12px}h2 span{float:right;font-size:16px;color:#a5b5aa}ul{list-style:none;padding:0;margin:0;overflow:auto;min-height:0;scrollbar-color:#52695a #19211b}li{border-top:1px solid #304037;padding:9px 8px 9px 0}small{display:block;font-size:12px;margin-top:4px;line-height:1.6}[hidden]{display:none!important}</style>
<h1>OpenCode 文件书架</h1><p>项目、工具、记录、备份、产物，各归其位。原位保留的目录仍有引用；分类链接不会搬动运行文件。</p>
<p><a href="work/">当前任务</a>　<a href="deliverables/">交付产物</a>　<a href="README.md">使用说明</a></p>
<input type="search" placeholder="搜索名称或保留原因" aria-label="搜索文件书架"><main>''' + ''.join(cards) + '''</main>
<script>document.querySelector('input').addEventListener('input',e=>{const q=e.target.value.toLowerCase();document.querySelectorAll('li').forEach(x=>x.hidden=!x.textContent.toLowerCase().includes(q));document.querySelectorAll('section').forEach(x=>x.hidden=![...x.querySelectorAll('li')].some(i=>!i.hidden))})</script></html>''', encoding='utf8')
    return {'status': 'PASS', 'entries': len(rows), 'categories': dict(Counter(r['category'] for r in rows)),
            'index': str(shelf / 'README.md'), 'page': str(root / '书架.html')}

def session_file(root, session):
    return root / '.sessions' / (hashlib.sha256(session.encode()).hexdigest() + '.json')

def new_task(root, slug, session='', project=''):
    return Controller(root).package_new(slug, session, project)

def finish(root, directory, state):
    return Controller(root).package_finish(directory, state)

def doctor_numbers(issue):
    """What a line of the text report says beside the path: how many findings, and how many files the folders hold."""
    said = []
    if 'count' in issue:
        said.append(str(issue['count']) + ': ' + ', '.join(issue['examples']) + (', …' if issue['count'] > len(issue['examples']) else ''))
    if 'files' in issue:
        said.append(('at least ' if issue['counted'] != 'all' else '') + str(issue['files']) + ' files')
        if issue['unreadable_folders']:
            said.append(str(issue['unreadable_folders']) + ' folders could not be listed')
    return ' (' + '; '.join(said) + ')' if said else ''

def printable(value, encoding):
    """Text this stdout can take. JSON stays JSON whatever the encoding or a file's name."""
    if isinstance(value, str):
        return value.encode(encoding, 'backslashreplace').decode(encoding)
    text = json.dumps(value, indent=2, ensure_ascii=False)
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        text = json.dumps(value, indent=2)
    return text

def control_parser(sub):
    p = sub.add_parser('register', help='Adopt settled owned bytes, or publish --from scratch; returns stable artifact ID')
    p.add_argument('path'); p.add_argument('--from', dest='input_file'); p.add_argument('--kind', default='file')
    p.add_argument('--class', dest='category', choices=['source','artifact','generated','runtime','scratch','cache','backup','archive','quarantine','external'], default='artifact')
    p.add_argument('--provenance', type=Path, help='Path to an existing JSON provenance object; not a text label. Omit when unavailable.')
    for action in ('move','archive','restore','quarantine','tombstone'):
        p = sub.add_parser(action, help='Explicit managed lifecycle operation; inspect ID/revision first')
        p.add_argument('artifact_id'); p.add_argument('--expect', type=int, required=True)
        if action == 'move': p.add_argument('destination')
        if action == 'restore': p.add_argument('--to', dest='destination')
    p = sub.add_parser('link'); p.add_argument('artifact_id'); p.add_argument('destination')
    p = sub.add_parser('supersede'); p.add_argument('artifact_id'); p.add_argument('--previous', required=True); p.add_argument('--expect', type=int, required=True)
    p = sub.add_parser('relate'); p.add_argument('artifact_id'); p.add_argument('--input', action='append', default=[]); p.add_argument('--expect', type=int, required=True)
    p = sub.add_parser('retire-reference', help='Explicitly stop requiring an observe-only reference without changing its external owner')
    p.add_argument('artifact_id'); p.add_argument('--expect', type=int, required=True); p.add_argument('--reason', required=True)
    p = sub.add_parser('require-reference', help='Require an existing observe-only reference again; does not read its content')
    p.add_argument('artifact_id'); p.add_argument('--expect', type=int, required=True); p.add_argument('--reason', required=True)
    p = sub.add_parser('doctor', help='Read-only integrity checks, totals and findings folded by place: exit 0 clean, 2 integrity failure')
    p.add_argument('--json', action='store_true', dest='doctor_json')
    p.add_argument('--details', action='store_true', help='Every finding one by one, and all info')
    p.add_argument('--code', action='append', default=[], help='List the findings of this code one by one (repeatable)')
    p.add_argument('--under', help='List the findings at or below this path one by one')
    p = sub.add_parser('reconcile', help='Report first; --apply repairs only deterministic metadata/recovery')
    p.add_argument('--apply', action='store_true'); p.add_argument('--details', action='store_true', help='Every doctor finding one by one')
    p = sub.add_parser('migrate', help='Report/adopt legacy metadata without moving projects or runtime')
    p.add_argument('--apply', action='store_true')
    p = sub.add_parser('history'); p.add_argument('--artifact'); p.add_argument('--session'); p.add_argument('--operation'); p.add_argument('--limit', type=int, default=100)
    p = sub.add_parser('provenance'); p.add_argument('artifact_id')
    p = sub.add_parser('gc', help='Conservative retention preview; no automatic deletion')
    p.add_argument('--dry-run', action='store_true'); p.add_argument('--apply', action='store_true'); p.add_argument('--days', type=int, default=7)
    p = sub.add_parser('native-prepare', help=argparse.SUPPRESS)
    p = sub.add_parser('native-finish', help=argparse.SUPPRESS)
    p=sub.add_parser('accept',help='Record the current bytes as intended after a BYTES_DRIFT or HASH_MISMATCH; records unknown writer and previous hash, changes no file')
    p.add_argument('artifact_id');p.add_argument('--expect',type=int,required=True);p.add_argument('--reason',required=True)
    sub.add_parser('schema', help='Print controller artifact/event/registry and handoff input schemas')

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--home', type=Path, default=Path.home())
    ap.add_argument('--operation-id', help='Reuse exactly this ID only for an identical request retry')
    ap.add_argument('--json', action='store_true')
    sub = ap.add_subparsers(dest='command', required=True)
    p = sub.add_parser('new', help='Allocate a classified task without touching the project')
    p.add_argument('slug'); p.add_argument('--session', default=''); p.add_argument('--project', default='')
    p = sub.add_parser('finish'); p.add_argument('directory', type=Path)
    p.add_argument('--state', choices=['complete', 'partial', 'blocked'], default='complete')
    p = sub.add_parser('continue', help='Take an existing work package over: active again, bound to this session; changes no file')
    p.add_argument('directory', type=Path); p.add_argument('--session', default=os.environ.get('OPENCODE_WORKSPACE_SESSION', ''))
    sub.add_parser('catalog', help='Refresh read-only classification and links')
    sub.add_parser('status', help='List tasks and classified counts')
    p = sub.add_parser('handoff', help='Write portable MD/JSON handoff and validate declared dependencies')
    p.add_argument('directory', type=Path); p.add_argument('--from', dest='payload', type=Path, required=True)
    p = sub.add_parser('inspect', help='Check handoff identity and artifact freshness before resuming')
    p.add_argument('directory', type=Path)
    p = sub.add_parser('graph', help='Read-only Registry relationship projection; never schedules work')
    p.add_argument('graph_action', nargs='?', choices=['rebuild','validate'])
    control_parser(sub)
    sub.add_parser('plan', help='Preview unreferenced old task/report relocations')
    p = sub.add_parser('apply', help='Apply the reviewed plan, rechecking references and identity')
    p.add_argument('plan', type=Path)
    p = sub.add_parser('rollback', help='Reverse one relocation receipt; refuses conflicts')
    p.add_argument('receipt', type=Path)
    args = ap.parse_args()
    home = args.home.resolve()
    bound=os.environ.get('OPENCODE_FILES_BOUND_HOME')
    if bound and home!=Path(bound).resolve():raise Conflict('Native workspace controller is bound to '+bound+'; alternate HOME is denied before any mutation')
    if bound and args.command in ('native-prepare','native-finish') and os.environ.get('OPENCODE_FILES_NATIVE_BRIDGE')!='1':raise Conflict('Native bridge helpers are internal; use the public artifact/lifecycle commands')
    root = home / 'opencode'
    control = Controller(root)
    # The controller owns initialization under its permission check and lock.
    # Even a denied mutation or a read-only reconcile must not create directories.
    if args.command == 'new':
        value = control.package_new(args.slug, args.session, args.project,args.operation_id)
    elif args.command == 'finish':
        value = control.package_finish(args.directory,args.state,args.operation_id)
    elif args.command == 'continue':
        value = control.package_continue(args.directory,args.session,args.operation_id)
    elif args.command == 'status':
        state = control.read()
        tasks = [control.package_value(r) for r in state['artifacts'].values() if r['kind']=='work_package']
        value = {'authority':'SuperTask owns execution tasks; these are derived work-package views', 'tasks': tasks, 'catalog': str(root / 'shelf/README.md') if (root / 'shelf/README.md').is_file() else None, 'cli_help': str(Path(__file__).resolve().with_name('README.md')), 'catalog_status': 'available' if (root / 'shelf/README.md').is_file() else 'not_generated'}
    elif args.command == 'handoff':
        value = handoff.publish(root, args.directory, json.loads(args.payload.read_text()), write_json)
    elif args.command == 'inspect':
        target = str(args.directory)
        if target.startswith('art_'):
            row=control.identity(control.read(),target)
            value={'status':'FOUND','artifact':row,'next_action':'Use its ID and revision for lifecycle mutation; task state comes from SuperTask'}
        else:
            path=str(Path(os.path.abspath(args.directory)))
            row=next((r for r in control.read()['artifacts'].values() if r['canonical_path']==path),None)
            if row and row['kind']!='work_package':value={'status':'FOUND','artifact':row,'next_action':'Use this stable ID and current revision for lifecycle mutation'}
            else:value = handoff.inspect(root, args.directory) if (args.directory/'handoff.json').exists() else control.package_value(control.package_at(args.directory))
    elif args.command == 'graph':
        if args.graph_action=='rebuild':
            control.run('projection.rebuild',{},lambda state,op:{'paths':[],'changes':[],'physical':[{'kind':'none'}]},args.operation_id)
        value=control.graph()
        if args.graph_action=='validate':
            value={'status':'PASS' if (root/'graph.json').exists() and facts(json.loads((root/'graph.json').read_text()))==facts(value) else 'STALE','authority':'derived-only'}
    elif args.command == 'register':
        value=control.register(args.path,args.kind,args.category,args.operation_id,args.input_file,json.loads(args.provenance.read_text()) if args.provenance else None)
    elif args.command in ('move','archive','restore','quarantine','tombstone'):
        value=control.mutate(args.command,args.artifact_id,args.expect,getattr(args,'destination',None),args.operation_id)
    elif args.command == 'link':
        value=control.link(args.artifact_id,args.destination,args.operation_id)
    elif args.command in ('supersede','relate'):
        value=control.relate(args.artifact_id,args.expect,getattr(args,'input',None),getattr(args,'previous',None),args.operation_id)
    elif args.command == 'retire-reference':
        value=control.retire_reference(args.artifact_id,args.expect,args.reason,args.operation_id)
    elif args.command == 'require-reference':
        value=control.require_reference(args.artifact_id,args.expect,args.reason,args.operation_id)
    elif args.command == 'doctor':
        # Unregistered folders that are listed one by one are counted to the end, those of the short report for a bounded time.
        brief=not (args.details or args.code or args.under)
        value=control.doctor(brief=brief,codes=args.code,under=args.under,**({} if brief else {'count_seconds':None}))
    elif args.command == 'reconcile':
        value=control.reconcile(args.apply,brief=not args.details)
    elif args.command == 'migrate':
        value=control.migrate(args.apply)
    elif args.command == 'history':
        if not 1 <= args.limit <= 500: raise Conflict('history --limit must be 1..500')
        value=control.history(args.artifact,args.session,args.operation);value['total_count']=len(value['events']);value['events']=value['events'][-args.limit:]
    elif args.command == 'provenance':
        state=control.read();row=control.identity(state,args.artifact_id)
        value={'artifact':row,'lineage':[state['artifacts'][p] for p in row['inputs']],'operations':control.history(artifact_id=args.artifact_id)['events']}
    elif args.command == 'gc':
        value=control.gc(args.apply,args.days)
    elif args.command == 'accept':
        value=control.accept(args.artifact_id,args.expect,args.reason,args.operation_id)
    elif args.command == 'schema':
        release_dir = Path(__file__).resolve().parent
        value={'controller':json.loads((release_dir / 'control.schema.json').read_text()),'handoff':json.loads((release_dir / 'handoff.schema.json').read_text())}
    elif args.command in ('native-prepare','native-finish'):
        data=json.load(sys.stdin)
        value=control.native_prepare(data['targets'],data['expected_hashes'],data['operation_id'],data['correlation']) if args.command=='native-prepare' else control.native_finish(data['operation_id'],data['succeeded'])
        # From and to where this call took the Ledger: when nothing else was appended, what the caller knew of the packages still holds.
        value={**value,'ledger':[control.loaded,control.size]}
    elif args.command == 'catalog':
        value = catalog(home, root)
    elif args.command == 'plan':
        rows = inventory(home, root)
        value = {'schema': 'opencode.relocation/v1', 'created': now(), 'home': str(home),
                 'moves': [{'from': r['path'], 'to': str(root / 'archive' / r['category'] / r['name']),
                            'identity': r['identity']} for r in rows if r['movable']],
                 'held': [{'path': r['path'], 'reasons': r['hold']} for r in rows if r['owned_candidate'] and not r['movable']]}
        target = root / 'archive' / ('plan-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-'+secrets.token_hex(3)+'.json')
        control.bundle('legacy.plan-view',{target:encoded(value)+b'\n'})
        value['plan'] = str(target)
    elif args.command in ('apply', 'rollback'):
        record = json.loads((args.plan if args.command == 'apply' else args.receipt).read_text())
        if record.get('home') != str(home) or record.get('schema') != 'opencode.relocation/v1':
            raise ValueError('Relocation record does not belong to this home')
        if args.command == 'apply':
            allowed = {r['path']: r for r in inventory(home, root) if r['movable']}
            for move in record['moves']:
                source, dest = Path(move['from']), Path(move['to'])
                if str(source) not in allowed or allowed[str(source)]['identity'] != move['identity']:
                    raise ValueError('Source is changed, referenced or active: ' + str(source))
                if dest != root / 'archive' / allowed[str(source)]['category'] / source.name or dest.exists() or dest.is_symlink():
                    raise ValueError('Destination conflict: ' + str(dest))
        operation=control.legacy_transfer(record,args.command=='apply',args.operation_id)
        record.update(status='APPLIED' if args.command == 'apply' else 'ROLLED_BACK', updated=now())
        receipt = root / 'archive' / ('receipt-' + secrets.token_hex(6) + '.json')
        record['operation_id']=operation['operation_id']
        control.bundle('legacy.receipt-view',{receipt:encoded(record)+b'\n'})
        value = {'status': record['status'], 'moved': len(record['moves']), 'receipt': str(receipt), 'catalog': catalog(home, root),'operation_id':operation['operation_id']}
    encoding=getattr(sys.stdout,'encoding',None) or 'utf-8'
    if args.command=='doctor' and not args.json and not args.doctor_json:
        lines=['Workspace Integrity','']+[('PASS ' if value['status']=='PASS' else 'CHECK ')+check for check in value['checks']]
        lines+=[issue['code']+': '+issue['message']+doctor_numbers(issue)+' — '+issue['next_action']+(': '+issue['list'] if 'list' in issue else '') for issue in value['issues']]
        lines+=['','  '.join(code+' '+str(count) for code,count in value['codes'].items())]
        lines+=['Critical: '+str(value['critical'])+'  Warning: '+str(value['warning'])+'  Info: '+str(sum(value['info_codes'].values()))]
        print(printable('\n'.join(lines),encoding))
    else:
        print(printable(value,encoding))
    if args.command=='doctor' and value['critical'] or args.command=='graph' and value.get('status')=='STALE':
        sys.exit(2)

if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(json.dumps({'status': 'REFUSED', 'reason': str(error), **({'details': error.details} if getattr(error, 'details', None) else {})}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
