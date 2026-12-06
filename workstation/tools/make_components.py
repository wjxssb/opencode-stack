#!/usr/bin/env python3
"""Turn the derived runtime closure (tools/closure.py) into manifest/components.json for tools/snapshot.py.

Each closure root becomes part of a component named after the product it belongs to. State, secrets and system files
come from the private machine-move manifest, filtered to what this public stack carries. Hand decisions (what to
narrow, drop or add) live in workstation/curation.json so that a later run makes the same choices.

    python3 -I tools/make_components.py --closure closure.json --private ../opencode-setup/manifest/components.json
"""
import argparse, json, re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GROUPS = [  # (component id, title, regex on the path); first match wins
    ('units', 'systemd user units, drop-ins and enablement links of the stack', r'^\.config/(systemd/user|user-tmpfiles\.d)/'),
    ('config', 'OpenCode configuration: opencode.jsonc, AGENTS.md, agents, commands, skills, themes, TUI/CLI settings',
     r'^\.config/opencode(/|$)|^\.opencode(/|$)|^\.config/opencode-'),
    ('core', 'OpenCode Core (native build of the fork) with its toolchain, LSP servers, code helper and SSH payload',
     r'^\.local/share/opencode-runtime/|^\.local/bin/opencode$|^\.local/share/opencode/tokenizers'),
    ('kernel', 'CodeWhale Kernel (cwk): sidebar, background work and SuperTask authority',
     r'^\.local/share/cwk|^\.local/bin/cwk$|^\.local/share/opencode-supertask'),
    ('browser', 'Agent browser (tier1 / bsk): private Chrome profile driver, extension, whisper captions, private display and audio',
     r'^\.local/share/opencode-browser-|^\.config/opencode-browser-|^\.local/opt/opencode-resource-boundary'),
    ('screens', 'Agent screens: the side panel, live cards and the agent screen inside the terminal',
     r'^\.local/share/opencode-(agent-screens|desktop-look|screen-journal)|^\.local/bin/(opencode-agent-|vncviewer)'),
    ('memory', 'Memory v2.5 (conversation memory and recall) with its CPU embedder',
     r'^\.local/share/opencode-memory|^\.local/opt/opencode-rag-cpu|^\.local/share/engmem-local|^\.local/share/engineering-memory'),
    ('capabilities', 'Capability kernel and the desktop programs it drives: GIMP, Kdenlive, Blender, ComfyUI client, frame/video workers',
     r'^\.local/(share|opt)/(opencode-capabilit|opencode-blender|gimp|kdenlive|blender|opencode-comfy|opencode-frame|opencode-video|opencode-figures)'
     r'|^\.local/opt/(gimp|kdenlive)|^\.local/share/blender-'),
    ('plugins', 'OpenCode plugins: Trace, inline reviewer, safety guard, last model, goal, figures, visual, Kernel client, mission, MCP lazy loader and bridge',
     r'^\.local/share/opencode-(plugins|document|visual|visual-sandbox|mission|mcp-|files|voice|brand|replay|remote-pack|peer|agy-native)'
     r'|^\.local/opt/(opencode-|oc-)'),
    ('services', 'Service manager (ocsvc), stack self-heal, log caps, agy and helper commands',
     r'^\.local/(share|opt)/(ocsvc|opencode-stack-heal|logcap)|^\.local/opt/ocsvc|^\.local/bin/|^\.local/share/node-|^\.local/share/uv'),
]


def group_of(path):
    for cid, _title, rx in GROUPS:
        if re.search(rx, path):
            return cid
    return 'other'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--closure', required=True)
    ap.add_argument('--private', required=True, help='components.json of the private machine-move snapshot')
    a = ap.parse_args()
    closure = json.load(open(a.closure))
    private = json.load(open(a.private))
    cur = json.load(open(REPO / 'curation.json'))
    drop = [re.compile(x) for x in cur['drop']]

    comps = {}
    titles = {cid: t for cid, t, _ in GROUPS}
    titles['other'] = 'Other runtime files the stack uses'
    for prof, pdata in closure.items():
        if prof in cur['profiles_skip']:
            continue
        for row in pdata['roots']:
            p = row['path']
            for old, new in cur['narrow'].items():
                if p == old:
                    p = None
                    for n in new:
                        if n.startswith('@config-refs:'):
                            # the release(s) the live config names under that folder, whichever version is live now
                            pre = n.split(':', 1)[1]
                            cfg = (Path.home() / '.config/opencode/opencode.jsonc').read_text()
                            refs = set(re.findall(re.escape(str(Path.home()) + '/' + pre) + r'([^/"\s]+)', cfg))
                            for r in refs:
                                comps.setdefault((prof, group_of(pre + r)), set()).add(pre + r)
                            continue
                        comps.setdefault((prof, group_of(n)), set()).add(n)
            if p is None or any(d.search(p) for d in drop):
                continue
            comps.setdefault((prof, group_of(p)), set()).add(p)
    for prof, paths in cur['add'].items():
        for p in paths:
            comps.setdefault((prof, group_of(p)), set()).add(p)

    # a selector link is carried only with its target: a dangling ~/.local/bin/bun would shadow the user's own bun
    import os
    home = str(Path.home())
    allp = {p for ps in comps.values() for p in ps}
    for key, ps in comps.items():
        for p in sorted(ps):
            ab = os.path.join(home, p)
            if os.path.islink(ab):
                t = os.path.realpath(ab)
                if t.startswith(home + '/'):
                    tr = os.path.relpath(t, home)
                    if not any(tr == q or tr.startswith(q + '/') for q in allp):
                        ps.discard(p)
                        print(f'dropped link {p} -> {tr} (target not carried)')

    out_comps = []
    for (prof, cid), paths in sorted(comps.items(), key=lambda kv: (kv[0][0] != 'base', kv[0])):
        # drop paths inside another path of the same component
        keep = sorted(p for p in paths if not any(p != q and p.startswith(q + '/') for q in paths))
        c = {'id': cid if prof == 'base' else f'{prof}-{cid}', 'group': cid,
             'title': titles.get(cid, cid) + ('' if prof == 'base' else f' (profile {prof})'), 'paths': keep}
        if prof != 'base':
            c['profile'] = prof
        # the Core release is captured byte for byte (tools/snapshot.py compares it with the live release)
        c['exclude'] = [] if cid == 'core' else list(cur.get('exclude_all', []))
        if cid == 'config':
            c['exclude'] += cur['config_exclude']
            c['secret'] = [s['path'] for s in private['secrets'] if s['path'].startswith('.config/opencode')]
        if cid == 'units':
            c['exclude'] += ['**.bak*', '**.before-*', '**.preimage-*', '**.disabled*', '**.pre-*']
        ext = json.load(open(REPO / 'manifest/externals.json'))['externals']
        c['exclude'] += [e['path'] for e in ext if e.get('kind') == 'file' and any(
            e['path'].startswith(q + '/') for q in keep)]
        out_comps.append(c)

    system = [s for s in private['system'] if not any(re.search(x, s['path']) for x in cur['system_drop'])]
    secrets = [s for s in private['secrets'] if not any(re.search(x, s['path']) for x in cur['secret_drop'])]
    for s in secrets:
        if s['path'] in cur.get('secret_generated', []):
            s['how'] = 'generated'
            s['note'] = s.get('note', '') + ' (tools/install.py makes a new one on a new host)'
    manifest = {
        'schema': 'opencode-setup/components-v1',
        'home': private['home'],
        'repo': cur['repo'],
        'about': 'What tools/snapshot.py captures for the public OpenCode stack. Generated by tools/make_components.py '
                 'from the runtime closure (tools/closure.py) and curation.json. Paths are relative to home. State and '
                 'secrets are never uploaded.',
        'components': out_comps,
        'state': [st for st in private['state'] if any(
            r == st['path'] or r.startswith(st['path'] + '/') or st['path'].startswith(r + '/')
            for pdata in closure.values() for r in list(pdata['state_refs']) + [x['path'] for x in pdata['roots']])],
        'secrets': secrets,
        'system': system,
        'docker': {'images': [], 'networks': [], 'containers': []},
        'source': {},
        'closure_allow': private['closure_allow'] + cur['closure_allow'],
        'outside': cur.get('outside', {}),
    }
    (REPO / 'manifest').mkdir(exist_ok=True)
    (REPO / 'manifest/components.json').write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + '\n')
    for c in out_comps:
        print(f"{c['id']:28s} {len(c['paths']):4d} paths")


if __name__ == '__main__':
    main()
