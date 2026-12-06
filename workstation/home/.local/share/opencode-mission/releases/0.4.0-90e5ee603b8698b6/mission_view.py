#!/usr/bin/env python3
"""A mission as one tree, from the kernel ledger and its steps' results (2026-11-09, the user: Mission → Blender Geometry /
Image Generation / Video Rendering / Visual Verification / Trace, Checkpoint, Recovery, in the existing UI). The /mission
command prints it in the session; the kernel sidebar already shows the mission's worker as an agent.

  mission_view.py WORKFLOW [--socket kernel.sock] [--config mission.json]

0.2.0: the state and its reason come from the mission's status document (ledger + checkpoint), a result too large for the
ledger is read whole from its file, and a step of a worker this view has no line for is still shown (Other steps).
"""
import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mission  # noqa: E402

GROUPS = [('Blender Geometry', ('blender.scene', 'blender.export', 'verify.geometry')),
          ('Image Generation', ('image.keyframes',)),
          ('Video Rendering', ('video.render',)),
          ('Visual Verification', ('verify.keyframe', 'verify.video'))]


def short(sha):
    return sha[:12] if sha else '?'


def line_for(t, r, error=None):
    worker = t['spec'].get('worker')
    out = f'{t["key"]:<18} {t["status"]:<9}'
    if not r:
        return out + (f' {str(error)[:110]}' if error else '')
    q = r.get('quality') or {}
    if worker == 'blender.scene':
        out += f' scene.blend {short(r["outputs"][0]["sha256"])}'
    elif worker == 'blender.export':
        fr = r.get('frames') or {}
        out += f' {fr.get("count")} frames @ {fr.get("fps")} fps, {"×".join(map(str, r.get("resolution") or []))}, CPU ({(r.get("device") or {}).get("gl_renderer")})'
    elif worker == 'verify.geometry':
        out += f' validation {"PASS" if q.get("pass") else "FAIL " + ", ".join(q.get("failed") or [])}'
    elif worker == 'image.keyframes':
        d = r.get('device') or {}
        out += f' {len(r.get("outputs") or [])} candidates · {d.get("uuid", "?")[:12]}… on {d.get("host")} · VRAM peak {d.get("vram_peak_mib")} MiB'
    elif worker == 'verify.keyframe':
        c = q.get('chosen') or {}
        out += f' {"PASS" if q.get("pass") else "FAIL"} chosen seed {c.get("seed")} · edge recall {c.get("recall")} vs chance {c.get("chance_recall")}'
    elif worker == 'video.render':
        p = r.get('probe') or {}
        out += f' {r.get("tool", {}).get("backend")} · {p.get("width")}×{p.get("height")} {p.get("frames")} frames' + (' · FIXTURE, not a model' if r.get('fixture') else '')
    elif worker == 'verify.video':
        cats = q.get('categories') or {}
        out += ' ' + ' · '.join(f'{k.split("_")[0]} {"ok" if (v or {}).get("pass") else "FAIL"}' for k, v in cats.items() if isinstance(v, dict))
    else:
        outs = r.get('outputs') or []
        out += f' {worker} · {len(outs)} output{"" if len(outs) == 1 else "s"}' + (f' ({", ".join(sorted({o.get("role") or "?" for o in outs}))})' if outs else '')
        if r.get('fixture') or r.get('mock'):
            out += ' · FIXTURE, not a model'
    files = [o.get('files') for o in r.get('outputs') or [] if isinstance(o.get('files'), dict) and o['files'].get('artifact_id')]
    if files:
        out += f' · {", ".join(f["artifact_id"][:16] for f in files)}'
    return out


def render(m):
    seen = m.describe()
    tasks = m.tasks()
    results = m.results(tasks)
    progress = seen['progress']
    lines = [f'Mission {m.workflow} · {seen["state"]} · {progress["done"]}/{progress["total"]} steps done' + (f' · {seen["title"]}' if seen.get('title') else '')]
    if seen.get('why'):
        lines.append(f' │   why: {str(seen["why"])[:200]}')
    known = {w for _, workers in GROUPS for w in workers}
    groups = [*GROUPS, ('Other steps', tuple(sorted({t['spec'].get('worker') for t in tasks} - known, key=str)))]
    for title, workers in groups:
        mine = [t for t in tasks if t['spec'].get('worker') in workers]
        if not mine and title == 'Other steps':
            continue
        lines.append(f' ├── {title}')
        for j, t in enumerate(mine):
            error = m.error_of(t) if t['status'] == 'FAILED' else seen['problems'].get(t['key'])
            lines.append(f' │    {"└" if j == len(mine) - 1 else "├"}── {line_for(t, results.get(t["key"]), error)}')
    keys = [r.get('idempotency_key') for r in results.values() if r.get('idempotency_key')]
    attempts = {t['key']: t.get('attempts') for t in tasks if (t.get('attempts') or 0) > 1}
    last = seen.get('last_valid') or {}
    lines.append(' └── Trace / Checkpoint / Recovery')
    lines.append(f'      ├── ledger: cwk workflow {m.workflow}, {len(tasks)} tasks (task.* events hold every state change and result)')
    lines.append(f'      ├── checkpoint: {seen["sources"]["checkpoint"] or "none (read from the ledger alone)"}')
    lines.append(f'      ├── last valid step: {last.get("key") or "none"}' + (f' ({last["ended"]})' if last.get('ended') else ''))
    lines.append(f'      ├── producer keys: {len(keys)} ({", ".join(k.split(":", 1)[1] for k in keys)})')
    lines.append(f'      ├── re-run steps: {attempts or "none"}')
    lines.append(f'      └── next: {seen["next"]["action"]}')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('workflow')
    parser.add_argument('--socket', default=str(Path.home() / '.local/state/cwk/protected/kernel.sock'))
    parser.add_argument('--config', default=mission.default_config())
    args = parser.parse_args()
    import os
    config = Path(args.config)
    cfg = {k: v for k, v in (json.loads(config.read_text()) if config.exists() else {}).items() if k == 'state_root'}
    k = mission.Kernel(args.socket, f'mission-view-{os.getpid()}', role='operator')
    try:
        print(render(mission.Mission(k, 'user', cfg, args.workflow)))
    finally:
        k.close()


if __name__ == '__main__':
    main()
