#!/usr/bin/env python3
"""Write docs/COMPONENTS.md and docs/SECRETS.md from the manifest (or print release notes with --release-notes)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ocsetup as oc  # noqa: E402

RECREATE = {
    '.local/share/opencode/auth.json': '`opencode auth login` (zai-coding-plan / OpenCode Zen)',
    '.gemini/antigravity-cli/antigravity-oauth-token': 'run `agy` once and sign in',
    '.config/opencode/secrets/deepseek-api-key': 'DeepSeek console → API keys',
    '.config/opencode/secrets/context7-api-key': 'context7.com → dashboard',
}


def stats():
    out = {}
    for cid, rows in oc.load_index().items():
        files = [r for r in rows if r['t'] in ('f', 'h')]
        out[cid] = (len(rows), sum(r.get('z', 0) for r in files if r['t'] == 'f'),
                    sum(1 for r in files if r.get('k') == 'git'))
    return out


def components_md(comps, snap, st):
    lines = ['# 组件清单', '',
             f"快照 `{snap['tag']}`，{snap['created_at']}，来自 `{snap['host']}`（{snap['os']}）。",
             f"核心 OpenCode `{snap['core']['version']}`，二进制 sha256 `{snap['core']['binary_sha256'][:16]}…`。", '',
             '| 组件 | 内容 | 条目 | 大小 | 进 git 的文本文件 |', '|---|---|---:|---:|---:|']
    if snap.get('derived_from'):
        base = snap['derived_from']
        lines[4:4] = [f"本快照继承 `{base['tag']}`（{base['created_at']}）；仅刷新 CGCI 快照文件、索引及源码，其余内容保留基线。", '']
    for c in comps['components']:
        n, size, git = st.get(c['id'], (0, 0, 0))
        lines.append(f"| `{c['id']}` | {c['title']} | {n} | {oc.human(size)} | {git} |")
    n, size, git = st.get('system', (0, 0, 0))
    lines.append(f'| `system` | /etc 下的 Kernel 系统单元和 AppArmor 配置（安装时用 sudo） | {n} | {oc.human(size)} | {git} |')
    lines += ['', '每个组件包含的路径（相对于家目录）：', '']
    for c in comps['components']:
        lines.append(f"- **{c['id']}**")
        lines += [f'  - `{p}`' for p in c['paths']]
    lines += ['', '## 不在快照里的状态', '',
              '这些是运行中产生的数据，不上传。新电脑上要么从空状态开始，要么用 `tools/pull-from-old-machine.sh OLD --state` 从旧电脑拷过来。', '']
    lines += [f"- `{s['path']}`：{s['note']}" for s in comps['state']]
    return '\n'.join(lines) + '\n'


def secrets_md(comps):
    lines = ['# 密钥清单', '',
             '这些文件不在仓库里，也不在 Releases 里。新电脑上二选一：', '',
             '1. 从旧电脑拷：`tools/pull-from-old-machine.sh 旧电脑的ssh主机名`（只拷下表这些文件，走 SSH，不经过 GitHub）', '2. 手动放回下表的路径，或按“重新生成”一栏重新登录/申请', '',
             '| 路径（相对于家目录） | 用途 | 重新生成 |', '|---|---|---|']
    for s in comps['secrets']:
        lines.append(f"| `{s['path']}` | {s['note']} | {RECREATE.get(s['path'], '从旧电脑拷')} |")
    lines += ['', '另外两样登录状态不在任何文件清单里：', '',
              '- GitHub CLI：`gh auth login`（安装脚本下载 Releases 需要它；OpenCode 的 github MCP 也用它的 token）',
              '- SSH 密钥 `~/.ssh`：连 deb 等远程主机的 SSH 视图需要，自己拷']
    return '\n'.join(lines) + '\n'


def release_notes(snap, packs):
    need = [p for p in packs if p['name'] in snap['packs_needed']]
    return '\n'.join([
        f"OpenCode Stack, workstation snapshot of {snap['created_at']}.",
        '',
        *([f"- derived from `{snap['derived_from']['tag']}` ({snap['derived_from']['created_at']}); {snap['derived_from']['scope']}"] if snap.get('derived_from') else []),
        f"- core `{snap['core']['version']}`",
        f"- {snap['git_files']} text files in git, {snap['blobs']} binary blobs ({oc.human(snap['blob_bytes'])}) in "
        f"{len(need)} packs ({oc.human(sum(p['size'] for p in need))} compressed)",
        '',
        'Workstation: `git clone --recurse-submodules` this repository at this tag, then `cd workstation && ./install.sh` '
        '(any user; see docs/WORKSTATION.md). GPU node: `gpu-node/install.sh`. Watch: the APKs attached here, see docs/WATCH.md.',
    ]) + '\n'


def main():
    comps = oc.load_components()
    snap = oc.load_json(oc.MANIFEST / 'snapshot.json')
    packs = oc.load_json(oc.MANIFEST / 'packs.json', {'packs': []})['packs']
    if '--release-notes' in sys.argv:
        sys.stdout.write(release_notes(snap, packs))
        return
    docs = oc.REPO / 'docs'
    docs.mkdir(exist_ok=True)
    (docs / 'COMPONENTS.md').write_text(components_md(comps, snap, stats()))
    (docs / 'SECRETS.md').write_text(secrets_md(comps))
    print('wrote docs/COMPONENTS.md, docs/SECRETS.md')


if __name__ == '__main__':
    main()
