#!/usr/bin/env python3
"""The slim scene loop (round 10 ablation, the user: 「实测 Blender： 比较通用 bpy 脚本、精简 Scene Loop、完整 Scene Loop 三种方式，
裁剪掉不能提高成功率的复杂机制」): a specification, then build, then render, then a fresh look of the main model at the
render beside the photo, then a repair, with a bounded number of repairs. Nothing else: no measured gates, no stages,
no diagnosis or reflection forms, no minimality or outside-edit rules, no amendments, no second
opinions, no noise rules, no rollback. (0.2.0's mirror hint is gone again: the paired confirmation showed no gain,
pruned 5/12 vs slim 9/12, McNemar p = 0.22; the mirror_layout operation stays one of the typed operations.)

One MCP tool on stdio, `repair` (so that the host names it scene_repair, as the full loop's), with ops:
  guide {}                       the typed operations
  start {new | blend, spec}      the working .blend (made empty when `new`), the spec (its reference {image, size})
  build {ops | code, intent}     one edit (typed operations, or bpy code with a justification); not counted
  look {}                        the scene through its camera beside the photo, judged by a fresh look (scene_look.py,
                                 the same rubric as the full loop); counted against max_looks
  repair {ops | code, intent}    one edit, counted against max_repairs; after that the scene is delivered as it is
  export {out}                   the Geometry Package of the scene now (geopack.py, validated)
  status {}
The labels of a look are every top-level object of the scene (its parts take its colour): the scene's own objects,
whatever the specification says, so that a look needs nothing of the specification but the photo.
"""
import argparse
import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scene_loop as sl     # noqa: E402

VERSION = 'scene-slim-0.3.0'
write_lock = threading.Lock()
CFG = {}
RUN = {}                    # the run of the session being served (loaded per call: calls are one at a time, call_lock)
SESSION = {'id': 'default'}

DESCRIPTION = (
    'Build a Blender scene FILE that matches a reference photo, with no Blender window: a spec, then build edits, then a look, then repairs. '
    'op "guide" {}: the typed operations (read it first). '
    'op "start" {new: absolute path of the .blend to create | blend: an existing one, spec: absolute path of your Scene Specification JSON (its reference {image, size} is the photo)}. '
    'op "build" {intent, ops: [typed operations]} or {intent, code: bpy Python, justification}: one edit of the scene, as often as needed. '
    'op "look" {}: the scene through its camera beside the photo; a FRESH model (not you) names, per labelled object, what differs from the photo '
    '(shape, size, position, rotation, occlusion; severity 1 slight, 2 clearly wrong, 3 major), what is missing and the viewpoint; the picture comes back too. '
    'op "repair" {intent, ops | code}: one edit after a look, counted: {max_repairs} repairs, then the scene stays as it is. '
    'op "export" {out: absolute path of a new folder}: the Geometry Package of the scene now, validated. op "status" {}.')
OPS_DOC = None


def tool():
    return {'name': 'repair', 'description': DESCRIPTION.replace('{max_repairs}', str(CFG.get('max_repairs', 8))),
            'inputSchema': {'type': 'object', 'required': ['op'], 'properties': {
                'op': {'type': 'string', 'enum': ['guide', 'start', 'build', 'look', 'repair', 'export', 'status']},
                'blend': {'type': 'string'}, 'new': {'type': 'string'}, 'spec': {'type': 'string'}, 'intent': {'type': 'string'},
                'ops': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': True}}, 'code': {'type': 'string'},
                'justification': {'type': 'string'}, 'out': {'type': 'string'}}}}


class Refusal(RuntimeError):
    def __init__(self, code, message, **more):
        super().__init__(message)
        self.body = {'error': {'code': code, 'message': message, **more}}


def root():
    sid = ''.join(c for c in str(SESSION['id']) if c.isalnum() or c in '_-')[:80] or 'default'
    p = Path(CFG.get('state_root') or (Path.home() / '.local/state/scene-slim')) / 'slim' / sid
    p.mkdir(parents=True, exist_ok=True)
    return p


def backend():
    return sl.Backend(CFG, root())


def save():
    sl.write_whole(root() / 'run.json', RUN)


def load(session):
    SESSION['id'] = session or 'default'
    RUN.clear()
    RUN.update(sl.read_json(root() / 'run.json') or {})


def need_run():
    if not RUN.get('blend'):
        raise Refusal('NO_RUN', 'op "start" first')


def scene_objects(back, blend, tag):
    """[{name}] of every top-level object that shows (not a camera, light or empty without children): the labels."""
    res, problem = back.call({'op': 'observe', 'blend': str(blend), 'graph': True}, 240, tag)
    if problem:
        raise Refusal(problem['code'], f'the scene could not be read: {problem["message"]}')
    rows = res['graph']['objects'] if isinstance(res['graph'], dict) else res['graph']
    return [{'name': r['name']} for r in rows if r.get('parent') is None and r.get('type') not in ('CAMERA', 'LIGHT', 'SPEAKER', 'LIGHT_PROBE')
            and not (r.get('type') == 'EMPTY' and not r.get('children'))]


def op_guide(args):
    import scene_mcp
    return {'operations': scene_mcp.OPERATIONS, 'max_repairs': CFG.get('max_repairs', 8), 'max_looks': CFG.get('max_looks', 12)}


def op_start(args):
    spec_path = args.get('spec')
    if not spec_path or not Path(spec_path).is_file():
        raise Refusal('INVALID_INPUT', 'start needs spec: the absolute path of your specification JSON')
    try:
        spec = json.loads(Path(spec_path).read_text())
    except ValueError as e:
        raise Refusal('INVALID_SPEC', f'the specification is not JSON: {e}')
    ref = spec.get('reference') or {}
    if not ref.get('image') or not Path(str(ref['image'])).is_file():
        raise Refusal('NO_PHOTO', 'the specification needs reference {image: absolute path of the photo, size: [w, h]}')
    from PIL import Image
    size = list(Image.open(ref['image']).size)
    back = backend()
    if args.get('new'):
        blend = Path(args['new'])
        res, problem = back.call({'op': 'new', 'out': str(blend)}, 240, f'new-{int(time.time())}')
        if problem:
            raise Refusal(problem['code'], problem['message'])
    else:
        blend = Path(str(args.get('blend') or ''))
        if not blend.is_file():
            raise Refusal('INVALID_INPUT', 'start needs new (a .blend to create) or blend (an existing one)')
    RUN.clear()
    RUN.update({'blend': str(blend), 'spec': str(spec_path), 'photo': str(ref['image']), 'size': size, 'edits': 0, 'repairs': 0, 'looks': 0, 'started': sl.now(),
                'history': []})
    save()
    return {'started': True, 'blend': str(blend), 'photo': str(ref['image']), 'size': size, 'max_repairs': CFG.get('max_repairs', 8)}


def edit(args, kind):
    need_run()
    if kind == 'repair' and RUN['repairs'] >= int(CFG.get('max_repairs', 8)):
        raise Refusal('REPAIRS_SPENT', f'{RUN["repairs"]} repairs were made: the scene stays as it is; export it and report what is left')
    if not args.get('ops') and not args.get('code'):
        raise Refusal('INVALID_INPUT', f'{kind} needs ops (typed operations) or code (bpy) with a justification')
    n = RUN['edits'] + 1
    req = {'op': 'apply', 'blend': RUN['blend'], 'out': RUN['blend'], 'intent': str(args.get('intent') or kind)[:300], 'operation_id': f'slim-{n:04d}'}
    if args.get('ops'):
        req['ops'] = args['ops']
    if args.get('code'):
        req['code'] = args['code']
        req['justification'] = str(args.get('justification') or args.get('intent') or 'bpy')[:300]
    res, problem = backend().call(req, float(CFG.get('edit_s', 600)), f'edit-{n:04d}')
    if problem:
        raise Refusal(problem['code'], problem['message'])
    e = res.get('edit') or {}
    ok = bool(res.get('applied'))
    RUN['edits'] += 1
    if kind == 'repair':
        RUN['repairs'] += 1
    RUN['history'].append({'n': n, 'kind': kind, 'applied': ok, 'at': sl.now()})
    save()
    return {'applied': ok, 'kind': kind, 'error': e.get('error'), 'refuted': e.get('refuted'), 'touched': res.get('touched'),
            'repairs_left': int(CFG.get('max_repairs', 8)) - RUN['repairs']}


def op_look(args):
    import scene_look as sk
    need_run()
    if RUN['looks'] >= int(CFG.get('max_looks', 12)):
        raise Refusal('LOOKS_SPENT', f'{RUN["looks"]} looks were made: export the scene and report what is left')
    n = RUN['looks'] + 1
    back = backend()
    objs = scene_objects(back, RUN['blend'], f'graph-look-{n:03d}')
    spec = {'objects': objs}
    out = root() / 'looks'
    out.mkdir(exist_ok=True)
    res, problem = back.call({'op': 'observe', 'blend': RUN['blend'], 'spec': spec,
                              'look': {'size': RUN['size'], 'frame': 1, 'out': str(out / f'look-{n:03d}.png'), 'when': 'always'}}, 600, f'look-{n:03d}')
    lk = (res or {}).get('look') or {}
    if problem or not lk.get('rendered'):
        raise Refusal('NOT_RENDERED', f'the scene could not be rendered through its camera: {(problem or {}).get("message") or lk.get("why")}')
    rec = sk.look(CFG.get('look') or {}, {'session_id': args.get('_session')}, RUN['photo'], lk['png'], lk, objs, out, f'look-{n:03d}')
    sl.write_whole(out / f'look-{n:03d}.json', rec)
    RUN['looks'] += 1
    save()
    if rec.get('answer') is None:
        return {'looked': False, 'why': rec.get('error'), 'picture': rec.get('composite', {}).get('path'), '_images': [rec['composite']['path']] if rec.get('composite') else []}
    labels = {l: (lk['objects'].get(u) or {}).get('name') for l, u, _ in sk.labels_of(lk)}
    rows = []
    for o in rec['answer'].get('objects') or []:
        if not isinstance(o, dict):
            continue
        probs = [p for p in o.get('problems') or [] if isinstance(p, dict)]
        rows.append({'label': o.get('label'), 'object': labels.get(str(o.get('label'))), 'worst': max((sk.severity(p.get('severity')) for p in probs), default=0),
                     'problems': [{'kind': p.get('kind'), 'severity': sk.severity(p.get('severity')), 'say': str(p.get('say') or '')[:160]} for p in probs]})
    cam = rec['answer'].get('camera') if isinstance(rec['answer'].get('camera'), dict) else {}
    bad = [r for r in rows if r['worst'] >= sk.FAIL_AT]
    return {'looked': True, 'model': rec.get('model'), 'seconds': rec.get('seconds'), 'objects': rows,
            'missing': rec['answer'].get('missing') or [], 'camera': {'severity': sk.severity(cam.get('severity')), 'say': str(cam.get('say') or '')[:200]},
            'not_labelled': [r['name'] for r in objs if r['name'] not in labels.values()],
            'summary': f'{len(bad)} of {len(rows)} labelled objects clearly differ from the photo; viewpoint severity {sk.severity(cam.get("severity"))}',
            'repairs_left': int(CFG.get('max_repairs', 8)) - RUN['repairs'], 'picture': rec['composite']['path'], '_images': [rec['composite']['path']]}


def op_export(args):
    need_run()
    out = Path(str(args.get('out') or ''))
    if not out.is_absolute():
        raise Refusal('INVALID_INPUT', 'export needs out: the absolute path of a new folder')
    if out.exists() and any(out.iterdir()):
        raise Refusal('OUT_NOT_EMPTY', f'{out} exists and is not empty')
    res, problem = backend().call({'op': 'package', 'blend': RUN['blend'], 'out': str(out), 'label': Path(RUN['blend']).stem, 'preview': False},
                                  float(CFG.get('export_s', 1500)), f'package-{int(time.time())}')
    if problem:
        raise Refusal(problem['code'], f'the export did not finish: {problem["message"]}')
    if res.get('error'):
        raise Refusal(res['error']['code'], res['error']['message'])
    RUN.setdefault('packages', []).append({'path': str(out), 'pass': (res.get('validation') or {}).get('pass')})
    save()
    return {'package': str(out), 'validation': res.get('validation')}


def op_status(args):
    return {k: RUN.get(k) for k in ('blend', 'spec', 'photo', 'size', 'edits', 'repairs', 'looks', 'packages')}


OPS = {'guide': op_guide, 'start': op_start, 'build': lambda a: edit(a, 'build'), 'repair': lambda a: edit(a, 'repair'), 'look': op_look,
       'export': op_export, 'status': op_status}


def respond(message_id, result=None, error=None):
    body = {'jsonrpc': '2.0', 'id': message_id, **({'error': error} if error else {'result': result})}
    with write_lock:
        sys.stdout.write(json.dumps(body) + '\n')
        sys.stdout.flush()


call_lock = threading.Lock()


def handle_call(message_id, params):
    try:
        args = dict(params.get('arguments') or {})
        if params.get('name') != 'repair' or args.get('op') not in OPS:
            raise Refusal('INVALID_INPUT', f'op must be one of {sorted(OPS)}')
        args['_session'] = (params.get('_meta') or {}).get('ai.opencode/sessionID')
        with call_lock:                         # one edit or look at a time; each session has its own run
            load(args['_session'])
            result = OPS[args['op']](args)
    except Refusal as refusal:
        result = refusal.body
    except Exception as error:  # noqa: BLE001
        result = {'error': {'code': 'TOOL_FAILED', 'message': f'{type(error).__name__}: {error}'[:600]}}
    images = result.pop('_images', None) if isinstance(result, dict) else None
    result = json.loads(json.dumps(result, ensure_ascii=False, default=str))
    content = [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}]
    for p in images or []:
        try:
            import base64
            content.append({'type': 'image', 'data': base64.b64encode(Path(p).read_bytes()).decode(), 'mimeType': 'image/jpeg'})
        except OSError:
            pass
    respond(message_id, {'content': content, 'structuredContent': result})


def serve():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method, message_id = message.get('method'), message.get('id')
        if message_id is None:
            continue
        if method == 'initialize':
            respond(message_id, {'protocolVersion': message.get('params', {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}},
                                 'serverInfo': {'name': 'scene', 'version': VERSION}})
        elif method == 'tools/list':
            respond(message_id, {'tools': [tool()]})
        elif method == 'ping':
            respond(message_id, {})
        elif method == 'tools/call':
            threading.Thread(target=handle_call, args=(message_id, message.get('params') or {}), daemon=True).start()
        else:
            respond(message_id, error={'code': -32601, 'message': 'method not found'})


def main():
    global CFG
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--socket', help='accepted and unused: the line that starts scene_mcp.py can start this one unchanged')
    parser.add_argument('--call', nargs=1, metavar='JSON')
    a = parser.parse_args()
    CFG = json.loads(Path(a.config).read_text())
    if a.call:
        args = json.loads(a.call[0])
        load(args.get('_session'))
        try:
            print(json.dumps(OPS[args['op']](args), ensure_ascii=False, default=str))
        except Refusal as r:
            print(json.dumps(r.body))
            sys.exit(3)
    else:
        serve()


if __name__ == '__main__':
    main()
