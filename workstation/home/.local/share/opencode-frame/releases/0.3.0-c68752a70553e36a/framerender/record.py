"""The shot's record: one structured account of a render for whoever has to continue it (an agent that lost its
context, a Mission node, a person): where it stands, what to do next, what was refused and why, what the appearance
memory holds of each surface and which sides nobody has seen yet, where every reference came from.

Nothing here is a second store. The record is derived, each time it is asked for, from what the render writes anyway:

  ledger.jsonl                  every done step with its key and its files' hashes (the checkpoints), each frame's
                                candidates, the lookup of the memory made before it, the memory's hash after it
  status.json                   state, settings, counters
  appearance/appearance.json    the appearance memory: views, atlas cells, the Reference Bank and where each crop is from
  verify/report.json            the verifier's findings by class
  frames.json, video.mp4.json   what was delivered

record.json and brief.md are written beside them as views (they can be deleted and made again).

  trace        the steps in the order they were done: what ran, on what, how long, what it chose and what it refused
  checkpoints  the steps a resumed render will not do again, each checked now against its files (a file changed or gone:
               the step and what follows from it are done again)
  memory       per object: the surface cells held, the sides seen (and from which frame), the sides not seen; per frame,
               the share of the visible surface that was already held when the frame was made (the rest the model made up)
  next         one action, with the reason
"""
import json
import os
import time

from .appearance import AZ, EL
from .worker import sha256_file

SCHEMA = 'opencode.frame-shot-record/1'
# a direction an object is seen from, in its own coordinates, named for an asset that faces -Y (Blender's front view)
SIDES = ('right-front', 'front-right', 'front-left', 'left-front', 'left-back', 'back-left', 'back-right', 'right-back')
LEVELS = ('from below', 'level', 'from above')
KNOWN = 0.5                      # a frame shows a surface the memory holds when at least this share of it was seen before
CLASSES = ('GEOMETRY_MISMATCH', 'CAMERA_MISMATCH', 'TEXTURE_DRIFT', 'IDENTITY_DRIFT', 'TEMPORAL_FLICKER', 'OCCLUSION_ERROR', 'INPAINT_FAILURE', 'MODEL_FAILURE')


def side_name(b):
    """'6-1' -> 'back-right, level' (see SIDES)."""
    az, el = (int(x) for x in str(b).split('-'))
    return f'{SIDES[az % AZ]}, {LEVELS[min(el, EL - 1)]}'


def _json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return None


def _rows(workdir):
    """Every line of the ledger in order, and the last line of each key (what a resume reads)."""
    rows, last = [], {}
    path = os.path.join(workdir, 'ledger.jsonl')
    if os.path.exists(path):
        for line in open(path):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            rows.append(e)
            last[e['key']] = e
    return rows, last


def _alive(status):
    """Is the process that wrote 'running' still there? None when that cannot be told."""
    pid_file = status.get('pid_file')
    if not pid_file:
        return None
    try:
        pid = int(open(pid_file).read().split()[0])
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, IndexError):
        return False


def _receipts(e):
    """The model runs a step used: (run, seconds, vram, replayed) wherever the step keeps receipts."""
    found = []
    for c in e.get('candidates') or []:
        if isinstance(c, dict) and c.get('receipt'):
            found.append(c['receipt'])
    for k in ('receipt', 'receipts'):
        v = e.get(k)
        found += [v] if isinstance(v, dict) else [r for r in v or [] if isinstance(r, dict)]
    return found


def _trace(rows, last):
    out = []
    for e in rows:
        receipts = _receipts(e)
        row = {'at': e.get('at'), 'step': e.get('step'), 'key': e['key'], 'status': e.get('status')}
        for k in ('frame', 'a', 'b', 'seconds', 'chosen_by', 'how', 'version', 'new_share', 'kept'):
            if e.get(k) is not None:
                row[k] = e[k]
        if receipts:
            row['model'] = {'runs': [r.get('run') for r in receipts], 'seconds': round(sum(float(r.get('seconds') or 0) for r in receipts if not r.get('replayed')), 1),
                            'vram_peak_mib': max((r.get('vram_peak_mib') or 0 for r in receipts), default=None) or None,
                            'replayed': sum(1 for r in receipts if r.get('replayed'))}
        if e.get('candidates'):
            row['candidates'], row['rejected'] = len(e['candidates']), len(e.get('rejected') or [])
        if e.get('memory'):
            row['memory_known'] = e['memory'].get('known_share')
        if e.get('finding'):
            row['finding'] = {k: e['finding'].get(k) for k in ('kind', 'metric', 'value', 'threshold')}
        if e.get('files'):
            row['outputs'] = [f['sha256'][:16] for f in e['files']]
        if last.get(e['key']) is not e:
            row['superseded'] = True
        out.append(row)
    return out


def _checkpoints(last, check):
    out = []
    for e in last.values():
        row = {'key': e['key'], 'step': e.get('step'), 'at': e.get('at'), 'files': len(e.get('files') or [])}
        for k in ('frame', 'a', 'b', 'version'):
            if e.get(k) is not None:
                row[k] = e[k]
        if check:
            bad = [f['path'] for f in e.get('files') or [] if not os.path.exists(f['path']) or sha256_file(f['path']) != f['sha256']]
            row['valid'] = e.get('status') == 'done' and not bad
            if bad:
                row['changed_or_missing'] = bad
        out.append(row)
    return out


def _memory(appearance, last):
    """The appearance memory as the agent needs it: what is held of each object, which sides, from which frames; and
    frame by frame how much of what the frame shows was already held."""
    if not appearance:
        return None
    objects = {}
    for name, o in appearance.get('objects', {}).items():
        objects[name] = {'asset': o.get('asset'), 'character': o.get('character'), 'primed_from_earlier_shots': o.get('primed'), 'cells': o.get('cells'),
                         'sides_seen': {}, 'references': [],
                         # which object this is to the memory (uid: the scene's own id, kept through a rename; name: the
                         # package has none), what the store said of it, and its surface cells by what is known of them
                         'uid': o.get('uid'), 'identity': o.get('identity'), 'state': o.get('state'), 'surface': o.get('surface'),
                         'view_dependent_directions': o.get('view_dependent_directions') or [], 'against_memory': {}}
    for v in appearance.get('views') or []:
        for name, o in (v.get('objects') or {}).items():
            verdict = (o.get('against_memory') or {}).get('verdict')
            if name in objects and verdict:
                objects[name]['against_memory'][verdict] = objects[name]['against_memory'].get(verdict, 0) + 1
            if name in objects and o.get('first_seen_px') and o.get('bin') is not None:
                b = '-'.join(str(x) for x in o['bin'])
                side = objects[name]['sides_seen'].setdefault(b, {'side': side_name(b), 'first_frame': v['frame'], 'first_view': v.get('view'), 'surface_px': 0})
                side['surface_px'] += int(o['first_seen_px'])
    for e in appearance.get('references') or []:
        if e.get('object') in objects and e.get('path'):
            ok = os.path.exists(e['path'])
            objects[e['object']]['references'].append({'side': side_name(e['bin']), 'bin': e['bin'], 'path': e['path'], 'sha256': sha256_file(e['path']) if ok else None,
                                                       'from_frame': e.get('frame'), 'from_view': e.get('view'), 'from_shot': e.get('shot') or 'this shot', 'px': e.get('px'),
                                                       'missing': not ok or None})
    for name, o in objects.items():
        # what is not known of the object: the sides no accepted picture (of this shot or of the ones the store had)
        # saw it from, in 45 degree steps round it, and the cells that are held but not relied on
        level = {str(b).split('-')[0] for b in (appearance['objects'][name].get('directions') or [])}
        surface = o.get('surface') or {}
        o['unknown'] = {'sides_never_seen': [SIDES[az] for az in range(AZ) if str(az) not in level],
                        'cells_pending': {k: surface.get(k, 0) for k in ('unconfirmed', 'review')}}
    for o in objects.values():
        if o['character']:
            # the sides at eye level nobody has seen: when the camera gets there the model has nothing to keep to, so a
            # reference picture of that side (or accepting what it makes up, which is then kept) is a decision
            level = {b.split('-')[0] for b in o['sides_seen']}
            o['sides_unseen'] = [SIDES[az] for az in range(AZ) if str(az) not in level]
    frames, made_up = {}, {}
    for e in last.values():
        q = e.get('memory')
        if e.get('step') != 'frame.generate' or not q:
            continue
        frames[e['frame']] = {'known_share': q.get('known_share'), 'version': q.get('version')}
        for name, row in (q.get('objects') or {}).items():
            if row.get('character') and row.get('seen', 0) < KNOWN:
                made_up.setdefault(name, []).append({'frame': e['frame'], 'side': side_name(row['side']) if row.get('side') else None, 'held': row.get('seen'),
                                                     'crop_of_that_side': row.get('side_in_bank')})
    checkpoints = sorted((e for e in last.values() if e.get('step') == 'memory.checkpoint'), key=lambda e: e['frame'])
    store, kept = appearance.get('store') or {}, appearance.get('kept') or {}
    return {'schema': appearance.get('schema'), 'version': appearance.get('version'), 'views': len(appearance.get('views') or []), 'objects': objects,
            # the scene state the pictures were observed under, and what is not separated in them
            'snapshot': appearance.get('snapshot'), 'lighting': appearance.get('lighting'),
            # the store across shots: the version this shot started from, what of it was not used and why, the version
            # this shot left (its row in the store's journal.jsonl names this shot and its ledger)
            'store': {'path': store.get('store') or kept.get('store'), 'started_from': store.get('version'), 'kept_as': kept.get('version'),
                      'changed': kept.get('changed'), 'journal_row': kept.get('journal'), 'unused': store.get('unused') or [],
                      'evicted': {k: (kept.get('evicted') or {}).get(k) for k in ('state', 'versions_removed', 'content_dropped')} if kept.get('evicted') else None}
            if store or kept else None,
            'conflicts': appearance.get('conflicts') or [], 'conflict_threshold': appearance.get('conflict_threshold'),
            'without_memory': appearance.get('without_memory') or [], 'note': appearance.get('note'),
            'frames': frames, 'made_without_memory': {n: sorted(v, key=lambda r: r['frame']) for n, v in made_up.items()},
            'last_checkpoint': {k: checkpoints[-1].get(k) for k in ('frame', 'version', 'views', 'at')} if checkpoints else None,
            'diverged': [{'frame': e['frame'], 'recorded': e['replaces'], 'rebuilt': e['version']} for e in checkpoints if e.get('replaces')]}


def _findings(report, last):
    out = {'verified': bool(report), 'counts': {k: 0 for k in CLASSES}, 'worst': [], 'gate_misses': []}
    for e in last.values():
        if e.get('finding'):
            out['gate_misses'].append({'frame': e.get('frame'), 'step': e.get('step'), **{k: e['finding'].get(k) for k in ('kind', 'metric', 'value', 'threshold', 'detail')}})
    out['gate_misses'].sort(key=lambda r: r['frame'] or 0)
    if report:
        out['counts'].update(report.get('counts') or {})
        out['report'] = report.get('path')
        seen = set()
        for f in sorted(report.get('findings') or [], key=lambda f: -(float(f.get('value') or 0) / max(float(f.get('threshold') or 1), 1e-9))):
            if (f.get('kind'), f.get('object')) in seen or len(out['worst']) >= 8:
                continue
            seen.add((f.get('kind'), f.get('object')))
            out['worst'].append({k: f.get(k) for k in ('kind', 'frame', 'metric', 'value', 'threshold', 'detail', 'object', 'scope', 'evidence') if f.get(k) is not None})
        out['frames_with_findings'] = len(report.get('frames_with_findings') or [])
    return out


def _media(workdir, status):
    out = {}
    frames = _json(os.path.join(workdir, 'frames.json'))
    if frames:
        out['frames'] = {'dir': os.path.join(workdir, 'frames'), 'count': len(frames.get('frames') or []), 'manifest': os.path.join(workdir, 'frames.json')}
    for name in sorted(os.listdir(workdir)):
        if name.endswith('.mp4'):
            body = _json(os.path.join(workdir, name + '.json')) or {}
            video = body.get('video') or {}
            out.setdefault('videos', []).append({'path': os.path.join(workdir, name), 'sha256': video.get('sha256'), 'seconds': video.get('seconds'),
                                                 'encoder': body.get('encoder'), 'device': body.get('device'), 'record': os.path.join(workdir, name + '.json') if body else None})
    for name, what in (('guides', 'what the model was given as picture 1, frame by frame'), ('generated/rejected', 'candidates that were refused'),
                       ('structure', 'the geometry\'s edges or depth given as a reference'), ('verify/evidence', 'the verifier\'s pictures of its findings'),
                       ('appearance/references', 'the Reference Bank\'s crops')):
        p = os.path.join(workdir, name)
        if os.path.isdir(p):
            out[name] = {'dir': p, 'files': len(os.listdir(p)), 'what': what}
    if os.path.exists(os.path.join(workdir, 'host-gpus.csv')):
        out['host_gpus'] = os.path.join(workdir, 'host-gpus.csv')
    return out


def _capability(status, last):
    """What the shot was made with, as it was used: never what is merely configured."""
    settings = status.get('settings') or {}
    receipts = [r for e in last.values() for r in _receipts(e)]
    worker = settings.get('worker') or {}
    return {
        # a mock worker paints the clay on the CPU: its pictures are not model output, whatever else the record holds
        'image_model': {'used': bool(receipts) and worker.get('kind') != 'mock', 'mock': worker.get('kind') == 'mock',
                        'runs': len({r.get('run') for r in receipts if not r.get('replayed')}), 'worker': worker},
        'depth_or_edge_conditioning': {'used': False, 'why': 'the worker has no ControlNet or other geometry conditioning: geometry reaches the model only as pictures '
                                                              '(the guide; optionally the edges or depth map as one more reference), and is checked afterwards by the gate'},
        'structure_reference': settings.get('structure'),
        'segmentation_of_generated_detail': {'used': False, 'why': 'no segmentation model is installed: masks come from the Geometry Package\'s object ids'},
        'face_identity': {'used': False, 'why': 'no face model is installed: identity is the colour of the surface, point by point'},
        'video_model': {'used': False, 'why': 'no video model on the worker: frames are made one by one and encoded on the CPU'},
    }


def _other_guidance(settings):
    """Rendering again with other guidance than the run had: the guides and the structure it did not use."""
    used, structure = settings.get('guide'), settings.get('structure')
    other = ['--guide ' + ' or '.join(g for g in ('tint', 'memory') if g != used)] + ([] if structure == 'edges' else ['--structure edges'])
    ran = ' '.join(([f'--guide {used}'] if used else []) + ([f'--structure {structure}'] if structure else []))
    return f"render again with other guidance ({', '.join(other)})" + (f'; this run used {ran}' if ran else '')


def _memory_decisions(memory):
    """What the appearance memory leaves to decide: entries of the store the shot could not use."""
    out = []
    store = (memory or {}).get('store') or {}
    for u in store.get('unused') or []:
        if u.get('code') in ('STALE_MEMORY', 'AMBIGUOUS_NAME', 'SHAPE', 'MISSING'):
            out.append({'what': f"{u['name']}: {u['code']}", 'why': u.get('why'), 'do': u.get('do'),
                        'note': f"this shot made it without the memory and what it accepted is the store's entry now; the entry before is in version {store.get('started_from')} "
                                '(ops/appearance_memory.py rollback STORE VERSION)' if store.get('kept_as') else None})
    return out


def _memory_conflicts(memory):
    """Pictures that disagreed with what the memory held, from the same side: the memory kept what was first accepted
    and did not take what they added as known."""
    rows = (memory or {}).get('conflicts') or []
    if not rows:
        return None
    return {'count': len(rows), 'frames': sorted({c['frame'] for c in rows})[:24], 'objects': sorted({c['object'] for c in rows}),
            'threshold': rows[0].get('threshold'), 'kept': 'the memory keeps what was first accepted; what these pictures add is unconfirmed',
            'to_take_a_picture_instead': 'ops/appearance_memory.py update STORE PACKAGE FRAME PICTURE --replace all (a new version; rollback goes back)'}


def _next(state, alive, status, findings, media, memory, checkpoints):
    progress = status.get('progress') or {}
    if state == 'running':
        if alive is False:
            return {'action': 'resume', 'why': 'the status says running and its process is gone', 'how': 'run the same command again: every step in the ledger whose files '
                    'are unchanged is reused', 'command': status.get('command'), 'done_steps': len(checkpoints)}
        return {'action': 'wait', 'why': f"rendering: {progress.get('stage')} {progress.get('done')}/{progress.get('of')}", 'check_again': 'status.json changes with every frame'}
    if state == 'cancelled':
        return {'action': 'resume_or_drop', 'why': f"cancelled: {status.get('reason')}", 'how': 'the same command continues from the ledger; nothing runs until it is given',
                'command': status.get('command')}
    if state == 'failed':
        return {'action': 'fix_then_resume', 'why': f"failed: {status.get('reason')}", 'how': 'the failure is in status.json; the retries allowed were used, so the same '
                'command will fail the same way until the cause is gone', 'command': status.get('command')}
    if state != 'done':
        return {'action': 'start', 'why': 'no render has run in this folder'}
    invalid = [c for c in checkpoints if c.get('valid') is False]
    if invalid:
        return {'action': 'resume', 'why': f'{len(invalid)} done steps no longer match their files (first: {invalid[0]["step"]} {invalid[0].get("frame", "")})',
                'how': 'run the same command again: those steps and what follows from them are made again', 'command': status.get('command')}
    if not findings['verified']:
        return {'action': 'verify', 'why': 'the frames were written and not measured', 'how': 'ops/verify_shot.py WORKDIR'}
    counts = {k: v for k, v in findings['counts'].items() if v}
    if findings['gate_misses']:
        frames = [m['frame'] for m in findings['gate_misses']]
        return {'action': 'decide', 'why': f'{len(frames)} frames were kept although no candidate followed the geometry (frames {frames[:12]})',
                'options': ['look at them (guides/ and generated/) and accept', _other_guidance(status.get('settings') or {}),
                            'render those frames again with another seed'], 'findings': counts}
    held = _memory_decisions(memory)
    if held:
        return {'action': 'decide', 'why': 'the appearance memory needs a decision: ' + '; '.join(h['what'] for h in held), 'memory': held, 'findings': counts or None}
    unseen = {n: o['sides_unseen'] for n, o in (memory or {}).get('objects', {}).items() if o.get('sides_unseen')}
    disagreed = _memory_conflicts(memory)
    extra = {'memory_conflicts': disagreed} if disagreed else {}
    if counts:
        return {'action': 'review_findings', 'why': 'the verifier has findings: ' + ', '.join(f'{k} {v}' for k, v in counts.items()),
                'how': 'findings.worst names the frame and the picture of each; a finding is a measurement over a baseline threshold, not a verdict on the shot',
                'then': 'encode' if not media.get('videos') else 'deliver', **extra}
    if not media.get('videos'):
        return {'action': 'encode', 'why': 'the frames are verified and there is no video', 'how': 'ops/encode_shot.py WORKDIR (libx264 on the CPU)', **extra}
    return {'action': 'deliver', 'why': 'frames, verification and video are there', 'unseen_sides_for_later_shots': unseen or None, **extra}


def shot_record(workdir, check=True):
    """The record of the render in workdir (see the module's text). check: hash every checkpoint's files now."""
    workdir = os.path.abspath(workdir)
    status = _json(os.path.join(workdir, 'status.json')) or {}
    rows, last = _rows(workdir)
    appearance = _json(os.path.join(workdir, 'appearance', 'appearance.json'))
    report = _json(os.path.join(workdir, 'verify', 'report.json'))
    if report is not None:
        report['path'] = os.path.join(workdir, 'verify', 'report.json')
    state = status.get('state') or 'empty'
    alive = _alive(status) if state == 'running' else None
    checkpoints = _checkpoints(last, check)
    memory = _memory(appearance, last)
    findings = _findings(report, last)
    media = _media(workdir, status)
    rejected = [{'frame': e.get('frame'), 'step': e.get('step'), **r} for e in last.values() for r in e.get('rejected') or []]
    stats = status.get('stats') or {}
    record = {
        'schema': SCHEMA, 'made': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'workdir': workdir, 'package': status.get('package'), 'renderer': status.get('renderer'),
        'code': status.get('code'), 'mode': status.get('mode'), 'size': status.get('size'), 'settings': status.get('settings'),
        'state': {'state': 'interrupted' if state == 'running' and alive is False else state, 'terminal': state in ('done', 'failed', 'cancelled'),
                  'process_alive': alive, 'reason': status.get('reason'), 'progress': status.get('progress'), 'at': status.get('at'), 'seconds': status.get('seconds')},
        'next': _next(state, alive, status, findings, media, memory, checkpoints),
        'capability': _capability(status, last),
        'stats': {k: stats.get(k) for k in ('v100_runs', 'v100_replayed', 'v100_seconds', 'vram_peak_mib', 'frames_generated', 'frames_retried', 'gate_misses', 'retries',
                                            'steps_reused', 'anchors_generated', 'model_repairs', 'repair_regions', 'stage_seconds') if k in stats},
        'findings': findings,
        'memory': memory,
        'rejected': sorted(rejected, key=lambda r: (r['frame'] or 0)),
        'checkpoints': {'steps': len(checkpoints), 'valid': None if not check else sum(1 for c in checkpoints if c.get('valid')),
                        'invalid': [] if not check else [c for c in checkpoints if not c.get('valid')], 'last': checkpoints[-1] if checkpoints else None,
                        'by_step': {s: sum(1 for c in checkpoints if c['step'] == s) for s in sorted({c['step'] or '?' for c in checkpoints})}},
        'trace': _trace(rows, last),
        'media': media,
    }
    return record


def brief(record, limit=40):
    """The record as a page of text: what an agent reads first."""
    s, n, m, f = record['state'], record['next'], record.get('memory'), record['findings']
    lines = [f"# Shot record: {os.path.basename(record['workdir'])}", '',
             f"- state: **{s['state']}**" + (f" ({s['reason']})" if s.get('reason') else '') + f"; mode {record.get('mode')}, {record.get('renderer')}, "
             f"code {(record.get('code') or {}).get('commit')}{' +changes' if (record.get('code') or {}).get('dirty') else ''}",
             f"- next: **{n['action']}**: {n['why']}" + (f" ({n['how']})" if n.get('how') else '')]
    for o in n.get('options') or []:
        lines.append(f'  - {o}')
    st = record['stats']
    if st:
        lines.append(f"- model: {st.get('v100_runs')} runs, {st.get('v100_seconds')} s, peak {st.get('vram_peak_mib')} MiB; frames made {st.get('frames_generated')}, "
                     f"retried {st.get('frames_retried')}, kept below the gate {st.get('gate_misses')}; steps reused {st.get('steps_reused')}")
    c = record['checkpoints']
    lines.append(f"- checkpoints: {c['steps']} steps in the ledger" + (f", {c['valid']} match their files" if c['valid'] is not None else '') +
                 (f", {len(c['invalid'])} do not" if c['invalid'] else ''))
    cap = record['capability']
    if cap['image_model']['mock']:
        lines.append('- the pictures are from a MOCK worker (the clay painted on the CPU): not model output')
    lines.append(f"- geometry control: none in the model ({'the ' + cap['structure_reference'] + ' picture as a reference' if cap.get('structure_reference') else 'guide picture only'}); "
                 'no segmentation, face or video model was used')
    counts = {k: v for k, v in f['counts'].items() if v}
    lines.append('- findings: ' + (', '.join(f'{k} {v}' for k, v in counts.items()) if counts else ('none' if f['verified'] else 'not verified')))
    for w in f['worst'][:5]:
        lines.append(f"  - {w['kind']} frame {w.get('frame')}: {w.get('metric')} {w.get('value')} (threshold {w.get('threshold')})" + (f", {w['object']}" if w.get('object') else ''))
    if f['gate_misses']:
        lines.append(f"- kept below the gate: frames {[g['frame'] for g in f['gate_misses']][:limit]}")
    if m:
        lines += ['', f"## Appearance memory (version {m.get('version')}, {m.get('views')} views)"]
        for name, o in m['objects'].items():
            if not o.get('character'):
                continue
            seen = ', '.join(f"{v['side']} (frame {v['first_frame']})" for v in o['sides_seen'].values()) or 'nothing'
            lines.append(f"- {name}: seen {seen}; not seen: {', '.join(o.get('sides_unseen') or []) or 'none'}; {len(o['references'])} reference crops")
        for name, rows in (m.get('made_without_memory') or {}).items():
            lines.append(f"- {name} was made with less than half of its visible surface in the memory in frames {[r['frame'] for r in rows][:limit]}: "
                         'what the model made there is what the memory now holds of those surfaces')
        others = [n for n, o in m['objects'].items() if not o.get('character')]
        if others:
            lines.append(f"- scene objects held: {len(others)} ({', '.join(others[:12])})")
        if m.get('without_memory'):
            lines.append(f"- without memory: {', '.join(m['without_memory'])} ({m.get('note')})")
        st = m.get('store')
        if st:
            lines.append(f"- store: {st.get('path')}: started from version {st.get('started_from')}, kept as {st.get('kept_as')} (journal row {st.get('journal_row')}); "
                         f"scene snapshot {str(m.get('snapshot'))[:12]}; lighting {m.get('lighting')}")
            for u in st.get('unused') or []:
                lines.append(f"  - not used: {u.get('name')}: {u.get('code')}: {u.get('why')}. {u.get('do')}")
        by = {}
        for o in m['objects'].values():
            by[o.get('identity') or 'name'] = by.get(o.get('identity') or 'name', 0) + 1
        lines.append('- identity: ' + ', '.join(f'{n} by {k}' for k, n in sorted(by.items())))
        pending = {n: o['unknown']['cells_pending'] for n, o in m['objects'].items() if any((o.get('unknown') or {}).get('cells_pending', {}).values())}
        if pending:
            lines.append('- held but not relied on (cells): ' + ', '.join(f"{n} unconfirmed {v['unconfirmed']}, under review {v['review']}" for n, v in pending.items()))
        if m.get('conflicts'):
            lines.append(f"- {len(m['conflicts'])} pictures disagreed with what was held (chroma over {m['conflicts'][0].get('threshold')}, the baseline's): frames "
                         f"{sorted({c['frame'] for c in m['conflicts']})[:limit]}; the memory kept what was first accepted")
        if m.get('diverged'):
            lines.append(f"- the memory rebuilt on a resume differed from the recorded one at frames {[d['frame'] for d in m['diverged']]}")
    if record['rejected']:
        lines += ['', f"## Refused candidates ({len(record['rejected'])})"]
        for r in record['rejected'][:8]:
            lines.append(f"- frame {r['frame']}: {r.get('reason')} ({r.get('metric')} {r.get('value')} against {r.get('threshold')}); {r.get('path')}")
    media = record['media']
    if media:
        lines += ['', '## Media']
        for v in media.get('videos') or []:
            lines.append(f"- video: {v['path']}")
        for k, v in media.items():
            if isinstance(v, dict) and v.get('dir'):
                lines.append(f"- {k}: {v['dir']} ({v.get('files', v.get('count'))} files)")
    return '\n'.join(lines) + '\n'


def write_record(workdir, check=True):
    """record.json and brief.md in the workdir (views of the ledger; safe to delete). Returns the record."""
    record = shot_record(workdir, check=check)
    for name, text in (('record.json', json.dumps(record, indent=1, ensure_ascii=False, default=str)), ('brief.md', brief(record))):
        tmp = os.path.join(record['workdir'], name + '.tmp')
        open(tmp, 'w').write(text)
        os.replace(tmp, os.path.join(record['workdir'], name))
    return record
