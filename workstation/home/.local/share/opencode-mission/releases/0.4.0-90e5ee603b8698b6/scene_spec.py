#!/usr/bin/env python3
"""The Scene Specification (opencode.scene-spec/1): what a Blender scene should be, said before it is built or repaired
(2026-11-12, the user's P2-A: "LLM 根据用户文字、参考图片及 V100 视觉分析结果生成 Scene Specification … 建立 Schema
Validation。发现信息缺失、对象冲突、空间关系矛盾时 … 标注不确定性，不得凭空将估计结果当作事实").

  scene_spec.py check SPEC.json                 schema + contradictions; exit 0 valid, 1 not, with every problem named
  scene_spec.py gate-spec SPEC.json [--out F]   the gate spec (opencode.gate-spec/1) the quality gates take

  validate(spec)      {ok, errors[{path, code, message}], warnings[…]}: the JSON schema beside this file
                      (scene-spec.schema.json, checked here without a dependency) and then what a schema cannot say:
                      ids that are not there, a parent cycle, relations that cannot all hold, positions that contradict
                      a relation, a still object that an action moves, frames outside the timeline, two frame rates,
                      an estimate with no confidence or stored as certain, an assumption nobody can verify
  to_gate_spec(spec)  the deterministic translation: the same spec gives the same gate spec, byte for byte. An
                      object's `source` and `confidence` decide how tightly it is held (tolerance()), and every
                      expectation that is not the user's own word is listed under `provenance` with its source, its
                      confidence, the tolerance it got and how it is to be verified, so a failing check on it is
                      reported as a failed estimate, never as a broken fact.

Conventions: metres; +Z up; `left_of` = smaller X, `in_front_of` = smaller Y (nearer a camera that looks along +Y),
`above` = larger Z; a position is the object's origin. Nothing here opens Blender.
"""
import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

SCHEMA = 'opencode.scene-spec/1'
GATE_SCHEMA = 'opencode.gate-spec/1'
HERE = Path(__file__).resolve().parent
SENSOR_MM = 36.0                    # Blender's default sensor width: what a field of view is turned into a lens with
# how much looser an expectation is held per unit of doubt (1 - confidence), by where it came from
# (round 8: "model-vision" is what the model read from a photo by looking at it; the V100 vision worker that "vision"
# meant is gone, 2026-11-13)
WIDEN = {'position_m': {'user': 0.25, 'model-vision': 1.0, 'assumed': 1.0},
         'size_rel': {'user': 0.25, 'model-vision': 0.5, 'assumed': 0.5},
         'facing_deg': {'user': 20.0, 'model-vision': 45.0, 'assumed': 45.0}}
BASE = {'position_m': 0.02, 'size_rel': 0.05, 'facing_deg': 5.0}
ORDER = {'left_of': (0, -1), 'right_of': (0, 1), 'in_front_of': (1, -1), 'behind': (1, 1), 'above': (2, 1), 'below': (2, -1), 'on': (2, 1)}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def sha256(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def schema():
    return json.loads((HERE / 'scene-spec.schema.json').read_text())


# ---- the schema, checked without a dependency (the subset this schema uses) ---------------------------------------------
TYPES = {'object': dict, 'array': list, 'string': str, 'boolean': bool, 'null': type(None)}


def is_type(value, name):
    if name == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, TYPES[name])


def check_schema(value, rule, root, path, out):
    if '$ref' in rule:
        target = root
        for part in rule['$ref'].lstrip('#/').split('/'):
            target = target[part]
        return check_schema(value, target, root, path, out)
    if 'anyOf' in rule:
        tries = []
        for option in rule['anyOf']:
            found = []
            check_schema(value, option, root, path, found)
            if not found:
                break
            tries.append(found)
        else:
            out.append({'path': path, 'code': 'SCHEMA', 'message': 'matches none of the allowed forms: ' + '; '.join(t[0]['message'] for t in tries)})
        return
    if 'const' in rule and value != rule['const']:
        out.append({'path': path, 'code': 'SCHEMA', 'message': f'must be {rule["const"]!r}'})
        return
    if 'enum' in rule and value not in rule['enum']:
        out.append({'path': path, 'code': 'SCHEMA', 'message': f'{value!r} is not one of {rule["enum"]}'})
        return
    kinds = rule.get('type')
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not any(is_type(value, k) for k in kinds):
            out.append({'path': path, 'code': 'SCHEMA', 'message': f'must be {" or ".join(kinds)}, not {type(value).__name__}'})
            return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in rule and value < rule['minimum']:
            out.append({'path': path, 'code': 'SCHEMA', 'message': f'{value} is below {rule["minimum"]}'})
        if 'maximum' in rule and value > rule['maximum']:
            out.append({'path': path, 'code': 'SCHEMA', 'message': f'{value} is above {rule["maximum"]}'})
        if 'exclusiveMinimum' in rule and value <= rule['exclusiveMinimum']:
            out.append({'path': path, 'code': 'SCHEMA', 'message': f'{value} must be greater than {rule["exclusiveMinimum"]}'})
    if isinstance(value, str):
        if len(value) < rule.get('minLength', 0):
            out.append({'path': path, 'code': 'SCHEMA', 'message': 'must not be empty'})
        if 'pattern' in rule and not re.search(rule['pattern'], value):
            out.append({'path': path, 'code': 'SCHEMA', 'message': f'{value!r} does not match {rule["pattern"]}'})
    if isinstance(value, list):
        if len(value) < rule.get('minItems', 0) or len(value) > rule.get('maxItems', len(value)):
            out.append({'path': path, 'code': 'SCHEMA', 'message': f'has {len(value)} item(s); {rule.get("minItems", 0)}–{rule.get("maxItems", "any")} allowed'})
        if 'items' in rule:
            for i, item in enumerate(value):
                check_schema(item, rule['items'], root, f'{path}[{i}]', out)
    if isinstance(value, dict):
        for key in rule.get('required', []):
            if key not in value:
                out.append({'path': f'{path}.{key}' if path else key, 'code': 'SCHEMA', 'message': 'is required'})
        props = rule.get('properties', {})
        extra = rule.get('additionalProperties', True)
        for key, item in value.items():
            where = f'{path}.{key}' if path else key
            if key in props:
                check_schema(item, props[key], root, where, out)
            elif extra is False:
                out.append({'path': where, 'code': 'SCHEMA', 'message': 'is not a field of the scene specification'})
            elif isinstance(extra, dict):
                check_schema(item, extra, root, where, out)


# ---- what a schema cannot say ---------------------------------------------------------------------------------------------
def relations_of(o):
    return ([o['relation']] if o.get('relation') else []) + list(o.get('relations') or [])


def doubt(entry, default_source='user'):
    """(source, confidence) of an entry; the user's word without a confidence is certain."""
    source = entry.get('source') or default_source
    confidence = entry.get('confidence')
    return source, (1.0 if confidence is None and source == 'user' else confidence)


def contradictions(spec):
    errors, warnings = [], []

    def bad(path, code, message):
        errors.append({'path': path, 'code': code, 'message': message})

    objects = spec.get('objects') or []
    by_id = {}
    for i, o in enumerate(objects):
        if o['id'] in by_id:
            bad(f'objects[{i}].id', 'DUPLICATE_ID', f'{o["id"]!r} names two objects')
        by_id.setdefault(o['id'], o)
    for field in ('name', 'uid'):
        seen = {}
        for i, o in enumerate(objects):
            value = o.get(field) or (o['id'] if field == 'name' else None)
            if value is not None and value in seen:
                bad(f'objects[{i}].{field}', 'DUPLICATE_' + field.upper(), f'{o["id"]} and {seen[value]} are both bound to the {field} {value!r}')
            seen.setdefault(value, o['id'])

    def known(ref, path):
        if isinstance(ref, str) and ref not in by_id:
            bad(path, 'UNKNOWN_REF', f'{ref!r} is not an object of this specification')
            return False
        return isinstance(ref, str)

    for i, o in enumerate(objects):
        where = f'objects[{i}]'
        source, confidence = doubt(o)
        if source != 'user':
            if confidence is None:
                bad(where + '.confidence', 'ESTIMATE_WITHOUT_CONFIDENCE', f'{o["id"]} comes from {source}: an estimate needs a confidence')
            elif confidence >= 1.0:
                bad(where + '.confidence', 'ESTIMATE_AS_FACT', f'{o["id"]} comes from {source} with confidence {confidence}: an estimate is never certain')
        if source == 'assumed' and not o.get('to_verify_by') and not any(o['id'] in (a.get('about') or []) for a in spec.get('assumptions') or []):
            bad(where, 'ASSUMPTION_UNVERIFIABLE', f'{o["id"]} is assumed: say how it is to be verified (to_verify_by, or an assumption about it)')
        if o.get('parent') is not None:
            known(o['parent'], where + '.parent')
        facing = o.get('facing')
        if facing is not None:
            if ('toward' in facing) == ('direction' in facing):
                bad(where + '.facing', 'FACING', 'give exactly one of toward and direction')
            if isinstance(facing.get('toward'), str) and known(facing['toward'], where + '.facing.toward') and facing['toward'] == o['id']:
                bad(where + '.facing.toward', 'SELF_RELATION', f'{o["id"]} cannot face itself')
        if o.get('position') is not None and o.get('relation') is None and not relations_of(o):
            pass
        for j, rel in enumerate(relations_of(o)):
            rpath = f'{where}.relation' if o.get('relation') is rel else f'{where}.relations[{j - (1 if o.get("relation") else 0)}]'
            if known(rel['to'], rpath + '.to') and rel['to'] == o['id']:
                bad(rpath, 'SELF_RELATION', f'{o["id"]} is related to itself')
            if rel['kind'] == 'on' and o.get('on_ground') not in (None, False):
                bad(rpath, 'ON_GROUND_CONFLICT', f'{o["id"]} is said to stand on the ground and on {rel["to"]}')
    # a parent chain that comes back to itself
    for o in objects:
        seen, at = set(), o
        while at is not None and at.get('parent') in by_id:
            if at['id'] in seen:
                bad('objects', 'PARENT_CYCLE', f'the parents of {o["id"]} form a cycle through {at["id"]}')
                break
            seen.add(at['id'])
            at = by_id[at['parent']]
    # relations that order two objects along an axis: no cycle, and no position that says the opposite
    for axis, label in ((0, 'X'), (1, 'Y'), (2, 'Z')):
        less = {}       # a -> the objects that must have a larger coordinate
        for o in objects:
            for rel in relations_of(o):
                if rel['kind'] in ORDER and ORDER[rel['kind']][0] == axis and rel['to'] in by_id and rel['to'] != o['id']:
                    low, high = (o['id'], rel['to']) if ORDER[rel['kind']][1] < 0 else (rel['to'], o['id'])
                    less.setdefault(low, set()).add(high)
                    a, b = by_id[low].get('position'), by_id[high].get('position')
                    if a is not None and b is not None and a[axis] > b[axis] + 1e-9:
                        bad('objects', 'POSITION_RELATION_CONFLICT',
                            f'{o["id"]} is said to be {rel["kind"]} {rel["to"]}, but their positions put {low} at {label} = {a[axis]:g} and {high} at {b[axis]:g}')
        state = {}

        def visit(n, trail):
            if state.get(n) == 1:
                bad('objects', 'RELATION_CYCLE', f'the relations along {label} cannot all hold: ' + ' < '.join(trail[trail.index(n):] + [n]))
                return
            if state.get(n) == 2:
                return
            state[n] = 1
            for m in sorted(less.get(n, ())):
                visit(m, trail + [n])
            state[n] = 2
        for n in sorted(less):
            visit(n, [])
    for o in objects:
        for rel in relations_of(o):
            other = by_id.get(rel['to'])
            if rel['kind'] in ('near', 'apart') and other and o.get('position') is not None and other.get('position') is not None and rel.get('gap') is not None:
                d = math.dist(o['position'], other['position'])
                if (rel['kind'] == 'near' and d > rel['gap'] + 1e-9) or (rel['kind'] == 'apart' and d < rel['gap'] - 1e-9):
                    bad('objects', 'POSITION_RELATION_CONFLICT', f'{o["id"]} is said to be {rel["kind"]} {rel["to"]} (gap {rel["gap"]:g} m), but their positions are {d:.3f} m apart')
    counts = spec.get('counts') or {}
    if counts.get('total') is not None and counts['total'] < len(objects):
        bad('counts.total', 'COUNT_CONFLICT', f'{len(objects)} objects are specified, the total says {counts["total"]}')
    for kind, n in (counts.get('by_type') or {}).items():
        have = sum(1 for o in objects if o.get('type') == kind.upper())
        if have > n:
            bad(f'counts.by_type.{kind}', 'COUNT_CONFLICT', f'{have} objects of type {kind} are specified, the count says {n}')
    for kind, n in (counts.get('by_semantic') or {}).items():
        have = sum(1 for o in objects if o.get('semantic_type') == kind)
        if have > n:
            bad(f'counts.by_semantic.{kind}', 'COUNT_CONFLICT', f'{have} objects that are a {kind} are specified, the count says {n}')
    cam = spec.get('camera')
    if cam:
        if known(cam['id'], 'camera.id') and by_id[cam['id']].get('type') not in (None, 'CAMERA'):
            bad('camera.id', 'CAMERA_NOT_CAMERA', f'{cam["id"]} is specified as a {by_id[cam["id"]]["type"]}')
        source, confidence = doubt(cam)
        if source != 'user' and confidence is None:
            bad('camera.confidence', 'ESTIMATE_WITHOUT_CONFIDENCE', f'the camera comes from {source}: an estimate needs a confidence')
        for i, s in enumerate((cam.get('framing') or {}).get('subjects') or []):
            known(s, f'camera.framing.subjects[{i}]')
        if cam.get('aims_at') is not None:
            known(cam['aims_at'], 'camera.aims_at')
        if isinstance((cam.get('pose') or {}).get('look_at'), str):
            known(cam['pose']['look_at'], 'camera.pose.look_at')
        lens = cam.get('lens_mm')
        if lens and lens[0] > lens[1]:
            bad('camera.lens_mm', 'RANGE', f'the lens range {lens} is empty')
        fov = cam.get('fov_deg')
        if isinstance(fov, list) and fov[0] > fov[1]:
            bad('camera.fov_deg', 'RANGE', f'the field-of-view range {fov} is empty')
        if lens and fov is not None and not (isinstance(fov, list) and fov[0] > fov[1]) and lens[0] <= lens[1]:
            lo, hi = lens_of_fov(fov)
            if hi < lens[0] - 1e-6 or lo > lens[1] + 1e-6:
                bad('camera', 'LENS_FOV_CONFLICT', f'a field of view of {fov}° is a lens of {lo:.1f}–{hi:.1f} mm (sensor {SENSOR_MM:g} mm), outside lens_mm {lens}')
    pairs = set()
    for i, pair in enumerate(spec.get('occlusion') or []):
        known(pair['front'], f'occlusion[{i}].front')
        known(pair['behind'], f'occlusion[{i}].behind')
        if pair['front'] == pair['behind']:
            bad(f'occlusion[{i}]', 'SELF_RELATION', f'{pair["front"]} cannot be in front of itself')
        if (pair['behind'], pair['front']) in pairs:
            bad(f'occlusion[{i}]', 'OCCLUSION_CONFLICT', f'{pair["front"]} and {pair["behind"]} are each said to be in front of the other')
        pairs.add((pair['front'], pair['behind']))
    timeline = spec.get('timeline')
    if timeline:
        start, end = timeline['frames']
        if start > end:
            bad('timeline.frames', 'RANGE', f'the frame range {timeline["frames"]} is empty')
        moves = {}
        for i, a in enumerate(timeline.get('actions') or []):
            where = f'timeline.actions[{i}]'
            ok = known(a['actor'], where + '.actor')
            if isinstance(a.get('target'), str):
                known(a['target'], where + '.target')
            if a['from'] > a['to'] or a['from'] < start or a['to'] > end:
                bad(where, 'FRAMES_OUT_OF_RANGE', f'{a["actor"]} {a["verb"]} over frames {a["from"]}–{a["to"]}: the timeline is {start}–{end}')
            if a['verb'] in ('move', 'follow_path') and ok and by_id[a['actor']].get('static'):
                bad(where, 'STATIC_MOVES', f'{a["actor"]} is specified as standing still, and this action moves it')
            if a['verb'] == 'move':
                for k in ('from_value', 'to_value'):
                    if a.get(k) is not None and len(a[k]) != 3:
                        bad(f'{where}.{k}', 'MOVE_VALUES', 'a move is from one position [x, y, z] to another')
            if a['verb'] in ('move', 'stay', 'follow_path'):
                for other, f0, f1 in moves.get(a['actor'], []):
                    if (other == 'stay') != (a['verb'] == 'stay') and f0 <= a['to'] and a['from'] <= f1:
                        bad(where, 'STATIC_MOVES', f'{a["actor"]} is said to move and to stay over the same frames ({max(f0, a["from"])}–{min(f1, a["to"])})')
                moves.setdefault(a['actor'], []).append((a['verb'], a['from'], a['to']))
            source, confidence = doubt(a)
            if source != 'user' and confidence is None:
                bad(where + '.confidence', 'ESTIMATE_WITHOUT_CONFIDENCE', f'this action comes from {source}: an estimate needs a confidence')
    out = spec.get('output') or {}
    if timeline and out.get('fps') is not None and abs(out['fps'] - timeline['fps']) > 1e-9:
        bad('output.fps', 'FPS_CONFLICT', f'the output says {out["fps"]} fps, the timeline {timeline["fps"]}')
    if timeline and out.get('frames') is not None and list(out['frames']) != list(timeline['frames']):
        bad('output.frames', 'FRAMES_CONFLICT', f'the output says frames {out["frames"]}, the timeline {timeline["frames"]}')
    no_pen = []
    for i, c in enumerate(spec.get('constraints') or []):
        where = f'constraints[{i}]'
        if c['kind'] == 'constraint':
            if not c.get('object') or not c.get('type'):
                bad(where, 'CONSTRAINT', 'a constraint names its object and its type')
            for k in ('object', 'target'):
                if c.get(k) is not None:
                    known(c[k], f'{where}.{k}')
        else:
            if not c.get('a') or not c.get('b') or c.get('a') == c.get('b'):
                bad(where, 'CONSTRAINT', 'no_penetration names two different objects (a, b)')
            elif known(c['a'], where + '.a') and known(c['b'], where + '.b'):
                no_pen.append((c['a'], c['b']))
    for a, b in no_pen:
        A, B = by_id[a], by_id[b]
        if all(x.get('position') is not None and x.get('size_m') is not None and None not in x['size_m'] for x in (A, B)):
            depth = min((A['size_m'][k] + B['size_m'][k]) / 2 - abs(A['position'][k] - B['position'][k]) for k in range(3))
            if depth > 0.02:
                bad('constraints', 'OVERLAP_CONFLICT', f'{a} and {b} must not run into each other, but as placed and sized they overlap by {depth:.3f} m')
    for i, a in enumerate(spec.get('assumptions') or []):
        for j, ref in enumerate(a.get('about') or []):
            known(ref, f'assumptions[{i}].about[{j}]')
    if not any(k in spec for k in ('camera', 'timeline', 'output')):
        warnings.append({'path': '', 'code': 'THIN', 'message': 'no camera, timeline or output is specified: those gates will only check what needs no specification'})
    return errors, warnings


def validate(spec):
    """{ok, errors, warnings}. Contradictions are looked for only in a spec the schema accepts."""
    errors = []
    if not isinstance(spec, dict):
        return {'ok': False, 'errors': [{'path': '', 'code': 'SCHEMA', 'message': 'a scene specification is a JSON object'}], 'warnings': []}
    rules = schema()
    check_schema(spec, rules, rules, '', errors)
    warnings = []
    if not errors:
        errors, warnings = contradictions(spec)
    return {'ok': not errors, 'errors': errors[:60], 'warnings': warnings}


# ---- the translation -----------------------------------------------------------------------------------------------------
def tolerance(kind, source, confidence):
    """How tightly an expectation is held: the gate's own tolerance, plus doubt times what its source allows."""
    return round(BASE[kind] + WIDEN[kind][source] * (1.0 - float(confidence)), 6)


def lens_of_fov(fov):
    """(min, max) lens in mm for a horizontal field of view (a number or a range), on the default sensor."""
    lo, hi = (fov, fov) if not isinstance(fov, list) else fov
    lens = [SENSOR_MM / (2.0 * math.tan(math.radians(f) / 2.0)) for f in (hi, lo)]
    if not isinstance(fov, list):
        lens = [lens[0] * 0.98, lens[1] * 1.02]         # a single number is met within 2 %
    return round(lens[0], 4), round(lens[1], 4)


def to_gate_spec(spec):
    """The gate spec of a VALID scene specification (validate first). Deterministic."""
    by_id = {o['id']: o for o in spec['objects']}

    def ref(i):
        o = by_id[i]
        return o.get('uid') or o.get('name') or o['id']

    def label(i):
        return by_id[i].get('name') or i

    provenance, objects, relations, closed, static = [], [], [], [], []

    def note(key, i, source, confidence, **more):
        if source != 'user' or confidence < 1.0:
            o = by_id.get(i) or {}
            provenance.append({'key': key, 'object': ref(i) if i in by_id else None, 'id': i, 'source': source, 'confidence': confidence,
                               **({'to_verify_by': o['to_verify_by']} if o.get('to_verify_by') else {}), **more})

    for o in spec['objects']:
        source, confidence = doubt(o)
        w = {**({'uid': o['uid']} if o.get('uid') else {}), 'name': label(o['id'])}
        for k in ('type', 'semantic_type'):
            if o.get(k):
                w[k] = o[k]
        if 'parent' in o:
            w['parent'] = ref(o['parent']) if o['parent'] is not None else None
        if o.get('position') is not None:
            w['position'] = [float(v) for v in o['position']]
            tol = tolerance('position_m', source, confidence)
            if tol != BASE['position_m']:
                w['position_tol'] = tol
            note('object.position', o['id'], source, confidence, tolerance={'position_m': tol})
        if o.get('size_m') is not None:
            w['size_m'] = o['size_m']
            tol = tolerance('size_rel', source, confidence)
            if tol != BASE['size_rel']:
                w['size_tol'] = tol
            note('object.size', o['id'], source, confidence, tolerance={'size_rel': tol})
        if o.get('on_ground') not in (None, False):
            w['on_ground'] = 0.0 if o['on_ground'] is True else float(o['on_ground'])
        facing = o.get('facing')
        rel_facing = next((r for r in relations_of(o) if r['kind'] == 'facing'), None)
        if facing is None and rel_facing is not None:
            facing = {'toward': rel_facing['to']}
        if facing is not None:
            limit = facing.get('max_angle_deg', tolerance('facing_deg', source, confidence))
            f = {'direction': facing['direction']} if 'direction' in facing else \
                {'toward': ref(facing['toward']) if isinstance(facing['toward'], str) else facing['toward']}
            if limit != BASE['facing_deg']:
                f['max_angle_deg'] = limit
            w['facing'] = f
            note('object.facing', o['id'], source, confidence, tolerance={'facing_deg': limit})
        if o.get('static'):
            w['static'] = True
        if o.get('closed'):
            closed.append(ref(o['id']))
        objects.append(w)
        for rel in relations_of(o):
            if rel['kind'] == 'facing':
                continue
            tol = rel.get('tol', tolerance('position_m', source, confidence))
            relations.append({'object': ref(o['id']), 'to': ref(rel['to']), 'kind': rel['kind'], **({'gap': rel['gap']} if rel.get('gap') is not None else {}), 'tol': tol})
            note('object.relation', o['id'], source, confidence, relation=rel['kind'], to=rel['to'], tolerance={'position_m': tol})
    out = {'schema': GATE_SCHEMA, 'scene': spec['scene'], 'stage': 'final', 'objects': objects}
    if relations:
        out['relations'] = relations
    counts = spec.get('counts')
    if counts:
        out['count'] = {k: counts[k] for k in ('total', 'by_type', 'by_semantic') if counts.get(k) is not None}
        if (counts.get('source') or 'assumed') != 'user':
            provenance.append({'key': 'object.count', 'object': None, 'id': None, 'source': counts.get('source') or 'assumed',
                               'confidence': float(counts.get('confidence', 0.5)), 'scene_level': True})
    constraints = [c for c in spec.get('constraints') or [] if c['kind'] == 'constraint']
    if closed:
        out['geometry'] = {'closed': closed}
    if constraints:
        out['constraints'] = [{'object': ref(c['object']), 'type': c['type'], **({'target': ref(c['target'])} if c.get('target') else {})} for c in constraints]
    timeline = spec.get('timeline')
    cam = spec.get('camera')
    if cam:
        source, confidence = doubt(cam)
        c = {'object': ref(cam['id'])}
        framing = cam.get('framing') or {}
        if framing.get('subjects'):
            c['subjects'] = [ref(s) for s in framing['subjects']]
            for k in ('min_in_frame', 'min_visible'):
                if framing.get(k) is not None:
                    c[k] = framing[k]
            # round 9: framing the writer estimated (a camera of source model-vision or assumed) is an estimate: a
            # failing in_frame / visible check on it says so, and op "amend" may correct it (Test A runs 2 and 4: "the
            # whole fridge in frame" where the photo itself cuts the fridge off)
            if source != 'user' or confidence < 1.0:
                for key in ('camera.in_frame', 'camera.visible'):
                    provenance.append({'key': key, 'object': None, 'id': cam['id'], 'source': source, 'confidence': confidence, 'scene_level': True,
                                       'framing': {k: framing.get(k) for k in ('subjects', 'min_in_frame', 'min_visible') if framing.get(k) is not None}})
        lens = cam.get('lens_mm')
        if lens is None and cam.get('fov_deg') is not None:
            lens = list(lens_of_fov(cam['fov_deg']))
        if lens is not None:
            if source != 'user' or confidence < 1.0:
                slack = 0.5 * (1.0 - confidence)                  # a doubted lens range is held wider by half the doubt
                lens = [round(lens[0] * (1 - slack), 4), round(lens[1] * (1 + slack), 4)]
                note('camera.lens', cam['id'], source, confidence, tolerance={'lens_mm': lens})
            c['lens_mm'] = [float(v) for v in lens]
        aims = cam.get('aims_at') or ((cam.get('pose') or {}).get('look_at') if isinstance((cam.get('pose') or {}).get('look_at'), str) else None)
        if aims:
            c['aims_at'] = ref(aims)
            # an aim the writer estimated (a camera of source model-vision or assumed) is an estimate like its lens: the
            # aim check says so, and op "amend" may correct it (CAMERA_HOW has aims_at, pose). Round 8, Test A run 3: GLM
            # aimed its photo-matched camera at a wall's centre, the photo looks down; the aim was refused as "the brief's"
            note('camera.aim', cam['id'], source, confidence, aims_at=aims)
        if (cam.get('pose') or {}).get('position') is not None:
            row = next(w for w, o in zip(objects, spec['objects']) if o['id'] == cam['id'])
            if 'position' not in row:
                row['position'] = [float(v) for v in cam['pose']['position']]
                tol = tolerance('position_m', source, confidence)
                if tol != BASE['position_m']:
                    row['position_tol'] = tol
                note('object.position', cam['id'], source, confidence, tolerance={'position_m': tol})
        if spec.get('occlusion'):
            c['occlusion'] = [{'front': ref(p['front']), 'behind': ref(p['behind'])} for p in spec['occlusion']]
            for p in spec['occlusion']:
                s, conf = doubt(p)
                note('camera.occlusion_order', p['front'], s, conf, behind=p['behind'])
        out['camera'] = c
    animation = {}
    if timeline:
        animation['frames'] = [int(v) for v in timeline['frames']]
        moving, keys = [], []
        for a in timeline.get('actions') or []:
            source, confidence = doubt(a)
            if a['verb'] == 'move':
                travel = a.get('min_travel_m')
                if travel is None and a.get('from_value') is not None and a.get('to_value') is not None:
                    travel = round(0.8 * math.dist(a['from_value'], a['to_value']), 6)
                moving.append({'object': ref(a['actor']), 'min_travel_m': 0.01 if travel is None else travel})
                tol = round(1e-3 + (tolerance('position_m', source, confidence) - BASE['position_m']), 6)
                for frame, value in ((a['from'], a.get('from_value')), (a['to'], a.get('to_value'))):
                    if value is not None:
                        keys.append({'object': ref(a['actor']), 'path': a.get('path') or 'location', 'frame': frame, 'value': [float(v) for v in value],
                                     **({'tol': tol} if tol != 1e-3 else {})})
                note('animation.keyframes', a['actor'], source, confidence, verb='move')
            elif a['verb'] == 'follow_path':
                moving.append({'object': ref(a['actor']), 'min_travel_m': a.get('min_travel_m', 0.01)})
            elif a['verb'] == 'stay':
                static.append(ref(a['actor']))
            elif a.get('path'):
                for frame, value in ((a['from'], a.get('from_value')), (a['to'], a.get('to_value'))):
                    keys.append({'object': ref(a['actor']), 'path': a['path'], 'frame': frame, **({'value': [float(v) for v in value]} if value is not None else {'value': None})})
        if moving:
            animation['moving'] = moving
        if keys:
            animation['keyframes'] = keys
    if static:
        animation['static'] = static
    pairs = [[ref(c['a']), ref(c['b'])] for c in spec.get('constraints') or [] if c['kind'] == 'no_penetration']
    if pairs:
        animation['no_penetration'] = pairs
    if animation:
        out['animation'] = animation
    output = dict(spec.get('output') or {})
    if timeline:
        output.setdefault('fps', timeline['fps'])
        output.setdefault('frames', [int(v) for v in timeline['frames']])
    if output:
        if output.get('fps') is not None and float(output['fps']) == int(output['fps']):
            output['fps'] = int(output['fps'])
        out['output'] = output
    ref_ = spec.get('reference')
    if ref_:
        # the photo stage (round 8): the scene rendered through its camera at the photo's size, compared by a fresh model
        out['photo'] = {'image': ref_['image'], 'size': [int(v) for v in ref_['size']], 'frame': int(ref_.get('frame') or (timeline or {}).get('frames', [1])[0])}
    if spec.get('thresholds'):
        out['thresholds'] = dict(spec['thresholds'])
    if provenance:
        out['provenance'] = provenance
    if spec.get('assumptions'):
        out['assumptions'] = [{'text': a['text'], 'to_verify_by': a['to_verify_by'], 'about': [ref(i) for i in a.get('about') or []]} for a in spec['assumptions']]
    out['from'] = {'schema': SCHEMA, 'sha256': sha256(spec)}
    return out


# ---- amendments: what the writer of a specification may correct in it without a person ------------------------------
# Only what the writer did not take from the brief: clauses whose source is not "user" (an estimate, an assumption,
# a derivation), and of those only the parts that say HOW the brief is met (where an assumed object stands, which keys
# an assumed motion has, the lens). What the brief says (every "user" clause), and everything that has no source of its
# own (framing, occlusion, no-penetration, counts, output, the timeline's frames), is never amended here.
OBJECT_HOW = ('position', 'size_m', 'facing', 'relation', 'relations', 'static', 'on_ground', 'closed', 'recipe')
CAMERA_HOW = ('lens_mm', 'fov_deg', 'pose', 'aims_at', 'framing')     # round 9: framing too, when the camera is the writer's estimate
ACTION_HOW = ('from_value', 'to_value', 'path', 'points', 'interpolation')     # an assumed action stays; how it is keyed may change


def is_user(entry):
    return doubt(entry)[0] == 'user'


def without_amendable(spec):
    """The specification with every amendable part taken out: what an amendment must leave exactly as it is."""
    out = json.loads(canonical(spec))
    for o in out.get('objects') or []:
        if not is_user(o):
            for k in OBJECT_HOW:
                o.pop(k, None)
    cam = out.get('camera')
    if cam and not is_user(cam):
        for k in CAMERA_HOW:
            cam.pop(k, None)
    tl = out.get('timeline')
    for a in (tl or {}).get('actions') or []:
        if not is_user(a):
            for k in ACTION_HOW:
                a.pop(k, None)
    out.pop('assumptions', None)
    out.pop('goal', None)
    if out.get('occlusion') is not None:
        # an occlusion pair the writer read from a photo (source not "user") is its estimate; the brief's stay
        out['occlusion'] = [p for p in out['occlusion'] if is_user(p)]
        if not out['occlusion']:
            out.pop('occlusion')
    counts = out.get('counts')
    if counts and (counts.get('source') or 'assumed') != 'user':
        out.pop('counts')       # counts the brief does not state are the writer's estimate (round 7: GLM deadlocked on its own count)
    return out


def brief_part(spec):
    """The requirements of the brief alone, as a valid specification: the amendable parts left out. Its gate spec is
    what every amendment is measured against: those checks must hold after it as they did before."""
    return without_amendable(spec)


def amendment_check(old, new):
    """Is `new` an amendment of `old` that changes only amendable parts? {ok, changed: [paths], problems: [...]}."""
    problems = []
    verdict = validate(new)
    if not verdict['ok']:
        return {'ok': False, 'changed': [], 'problems': [f'the amended specification is not valid: {e.get("code")}: {e.get("message", "")}'[:200] for e in verdict['errors'][:6]]}
    a, b = without_amendable(old), without_amendable(new)
    if canonical(a) != canonical(b):
        diff = sorted(k for k in set(a) | set(b) if canonical(a.get(k)) != canonical(b.get(k)))
        problems.append('it changes what the brief says or what has no source of its own (' + ', '.join(diff) + '): only clauses whose source is not "user" '
                        'may be corrected here, and of those only how they are met (an assumed object\'s placement, an assumed motion, the lens of an assumed camera)')
    changed = []
    ob, nb = {o['id']: o for o in old.get('objects') or []}, {o['id']: o for o in new.get('objects') or []}
    for i, o in ob.items():
        for k in OBJECT_HOW:
            if canonical(o.get(k)) != canonical((nb.get(i) or {}).get(k)):
                changed.append(f'objects[{i}].{k}')
    oc, nc = old.get('camera') or {}, new.get('camera') or {}
    changed += [f'camera.{k}' for k in CAMERA_HOW if canonical(oc.get(k)) != canonical(nc.get(k))]
    oa, na = (old.get('timeline') or {}).get('actions') or [], (new.get('timeline') or {}).get('actions') or []
    for i, (x, y) in enumerate(zip(oa, na)):
        for k in ACTION_HOW:
            if canonical(x.get(k)) != canonical(y.get(k)):
                changed.append(f'timeline.actions[{i}] ({x["actor"]} {x["verb"]}).{k}')
    if canonical(old.get('assumptions')) != canonical(new.get('assumptions')):
        changed.append('assumptions')
    if canonical(old.get('occlusion')) != canonical(new.get('occlusion')):
        changed.append('occlusion')
    if canonical(old.get('counts')) != canonical(new.get('counts')) and ((old.get('counts') or {}).get('source') or 'assumed') != 'user':
        changed.append('counts')
    if not changed and not problems:
        problems.append('the amended specification is the same as the one in force')
    return {'ok': not problems, 'changed': changed, 'problems': problems}


# ---- the layout mirrored (round 9) ------------------------------------------------------------------------------------
SWAP_X = {'left_of': 'right_of', 'right_of': 'left_of'}
SWAP_Y = {'in_front_of': 'behind', 'behind': 'in_front_of'}


def mirrored(spec, point, normal):
    """The specification of the same layout mirrored about the vertical plane through `point` with horizontal unit
    `normal` (the camera's vertical plane; scene_ops mirror_layout does the same to the scene): every position, the
    camera's pose, move values and facing directions are reflected; a relation along the axis the plane cuts swaps
    (left_of <-> right_of when the normal runs along X, in_front_of <-> behind along Y). Only how clauses are met
    changes: amendment_check decides whether that is the writer's to change (a "user" position is not)."""
    out = json.loads(canonical(spec))
    px, py = float(point[0]), float(point[1])
    nx, ny = float(normal[0]), float(normal[1])
    length = math.hypot(nx, ny) or 1.0
    nx, ny = nx / length, ny / length

    def flip(p):
        if p is None or len(p) < 2 or p[0] is None or p[1] is None:
            return p
        d = (p[0] - px) * nx + (p[1] - py) * ny
        q = list(p)
        q[0], q[1] = round(p[0] - 2 * d * nx, 6), round(p[1] - 2 * d * ny, 6)
        return q

    def flip_dir(v):
        if v is None or len(v) < 2:
            return v
        d = v[0] * nx + v[1] * ny
        q = list(v)
        q[0], q[1] = round(v[0] - 2 * d * nx, 6), round(v[1] - 2 * d * ny, 6)
        return q
    swap = SWAP_X if abs(nx) >= 0.7 else SWAP_Y if abs(ny) >= 0.7 else {}
    for o in out.get('objects') or []:
        if o.get('position') is not None:
            o['position'] = flip(o['position'])
        f = o.get('facing')
        if isinstance(f, dict) and f.get('direction') is not None:
            f['direction'] = flip_dir(f['direction'])
        if isinstance(f, dict) and isinstance(f.get('toward'), list):
            f['toward'] = flip(f['toward'])
        for rel in ([o['relation']] if o.get('relation') else []) + list(o.get('relations') or []):
            if rel.get('kind') in swap:
                rel['kind'] = swap[rel['kind']]
    cam = out.get('camera') or {}
    pose = cam.get('pose') or {}
    if isinstance(pose.get('position'), list):
        pose['position'] = flip(pose['position'])
    if isinstance(pose.get('look_at'), list):
        pose['look_at'] = flip(pose['look_at'])
    for a in (out.get('timeline') or {}).get('actions') or []:
        for k in ('from_value', 'to_value'):
            if isinstance(a.get(k), list) and len(a[k]) == 3 and (a.get('path') in (None, 'location')):
                a[k] = flip(a[k])
    return out


def main():
    ap = argparse.ArgumentParser(description='Check a Scene Specification, or turn it into the gate spec.')
    ap.add_argument('op', choices=['check', 'gate-spec'])
    ap.add_argument('spec')
    ap.add_argument('--out')
    a = ap.parse_args()
    spec = json.loads(Path(a.spec).read_text())
    verdict = validate(spec)
    if a.op == 'check' or not verdict['ok']:
        print(json.dumps(verdict, indent=1, ensure_ascii=False))
        sys.exit(0 if verdict['ok'] else 1)
    text = json.dumps(to_gate_spec(spec), indent=1, ensure_ascii=False) + '\n'
    if a.out:
        Path(a.out).write_text(text)
    else:
        sys.stdout.write(text)


if __name__ == '__main__':
    main()
