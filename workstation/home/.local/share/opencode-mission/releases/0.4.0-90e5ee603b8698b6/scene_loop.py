#!/usr/bin/env python3
"""The reflective self-correction loop of a Blender scene, enforced in code (2026-11-12, the user's P4: "OBSERVE →
EVALUATE → DIAGNOSE → REFLECT → REPAIR → VERIFY → COMMIT … 必须防止「LLM 修复 → 产生新错误 → LLM 再修复」的无限震荡" and
"真正值得重点验收的是：opencode 能否在没有人工逐步指导的情况下，自己发现 Blender 场景里的错误，准确定位并修正，同时不破坏已经
完成的部分").

A model supplies two things, as fields: a Reflection on a Diagnosis, and a Repair plan. Everything else is this code:

  OBSERVE    the head step's file is measured in a Blender of its own: scene state (snapshot hash), scene graph, every
             quality gate against the gate spec. An observation belongs to one snapshot; nothing older is reused.
  EVALUATE   the stages in order (object, geometry, camera, animation, output: each a quality gate measured by Blender;
             then photo, when the specification has a reference photo: once every measured gate passes, the scene is
             rendered through its camera and a FRESH multimodal model compares it with the photo under a fixed rubric,
             scene_look.py; its findings are checks per object, judged, never measurements). A stage whose gate holds
             is committed with a checkpoint; the first one that does not is where the loop works.
  DIAGNOSE   one Diagnosis per (stage, gate key) from the failing checks and their evidence: failure id, objects by
             uid, the measure, a suspected cause from a rule (never above 0.5 confidence without measured evidence, and
             lower when the expectation is an estimate), a suggestion when a typed operation would put it right, what
             else fails on the same objects, the stages it may affect, and lessons from earlier verified repairs.
  REFLECT    refused unless the eight answers are there and cite the Diagnosis' evidence; `touch` names the uids the
             repair may change.
  REPAIR     typed operations, each on an object in `touch`; applied as one edit to a COPY of the head step.
  VERIFY     the result is read again from its file by a second Blender: gates before/after, what was fixed, new
             failures, earlier passes that now fail, uids changed outside `touch` (Scene Diff v2, recomputed from the
             two files and compared with what the edit reported: a record that disagrees with the files is refused).
  COMMIT     better and nothing broken → the copy becomes the next step, with a checkpoint. Anything worse, or no real
             improvement → the copy is dropped: the head step never changed, so the rollback is exact.

Bounds, kept in the run's own state and keyed by (stage, gate key), which a caller cannot name or rename: 3 attempts;
two attempts without real improvement (failing checks and primary measure better by less than 5 %); an outcome
signature (stage, failing keys, uids, bucketed measures) seen before; refusals; a time budget per node and per run.
A node that reaches a bound is BLOCKED for a person, with the evidence; the run goes on with what it can still do
and ends BLOCKED, never in a loop and never as a pass. Only `reopen` (a person, on the command line) lifts a bound.

State survives a kill: run.json is rewritten whole after every transition, an attempt is written down before it is
applied, and step files are never modified. A run taken up again continues from the last committed step; an attempt
that was in flight is applied again from that step.

Records (records.jsonl, append-only): open, evaluate, diagnosis, reflection, repair, verification, commit, rollback,
checkpoint, blocked, resume, lesson, done; each with the run, stage, attempt, scene step and snapshot, uids, the
caller's trace and span ids, and the versions. As a mission (mission.py workers scene.open, scene.stage,
verify.scene) the run lives in the mission's folder and its checkpoint; the gates are acceptance signals
(blender_gate:<scene>#<stage>.<gate>). A lesson is written only from a verified repair and is trusted only after a
second verified repair on a different scene (lessons.jsonl: the record Engineering Memory can take; see MEMORY SEAM).

  scene_loop.py status RUN_DIR              what the run is waiting for, as the tool shows it
  scene_loop.py records RUN_DIR [--kind K]  the records
  scene_loop.py reopen RUN_DIR NODE --by NAME --reason TEXT    a person lifts a node's bounds
  scene_loop.py release RUN_DIR --by NAME --reason TEXT        a person lets an ended run's scene be started afresh
"""
import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

VERSION = 'scene-loop-0.5.0'
SCHEMA = 'opencode.scene-loop/1'
RECORD_SCHEMA = 'opencode.scene-loop.record/1'
LESSON_SCHEMA = 'opencode.scene-lesson/1'
STAGES = (('object', ('object',)), ('geometry', ('geometry',)), ('camera', ('camera',)), ('animation', ('animation',)), ('output', ('output',)),
          ('photo', ('photo',)))         # round 8: a fresh model compares the scene with the photo, once every measured stage passes
BOUNDS = {'attempts': 3, 'no_improvement': 2, 'improve_ratio': 0.05, 'refusals': 6, 'run_s': 3600.0, 'node_s': 1500.0,
          'infra_retries': 1, 'resumes': 3, 'apply_s': 240.0, 'observe_s': 240.0, 'touch_max': 12, 'ops_max': 12,
          'build_edits': 40, 'build_ops': 40, 'build_refusals': 12, 'amendments': 2}
MAY_AFFECT = {'object': ['geometry', 'camera', 'animation', 'photo'], 'geometry': ['camera', 'animation', 'photo'], 'camera': ['animation', 'output', 'photo'],
              'animation': ['camera', 'output'], 'output': [], 'photo': ['object', 'geometry', 'camera']}
OPS = ('create', 'transform', 'set', 'material', 'modifier', 'rename', 'delete', 'parent', 'select', 'camera', 'keyframe', 'path_follow',
       'constraint', 'collection', 'join', 'separate', 'duplicate', 'proxy_character', 'face', 'mesh_repair', 'recipe', 'mirror_layout')
# what an operation may do to a mesh's own geometry (vertex, edge and face counts, the box of its vertices):
#   same    nothing                       faces   more faces, nothing else (an open boundary closed)
#   fewer   fewer of each, a box no larger (doubles merged, loose parts removed)      any   whatever it does
FOOTPRINT = {'mesh_repair:normals_outward': 'same', 'mesh_repair:fill_holes': 'faces', 'mesh_repair:merge_doubles': 'fewer', 'mesh_repair:delete_loose': 'fewer',
             'modifier': 'any', 'join': 'any', 'separate': 'any', 'delete': 'any', 'create': 'any', 'duplicate': 'any', 'proxy_character': 'any',
             'recipe': 'recipe'}       # an object made of its parts: same place, same outer box (the parts are new children)
MAKES = ('create', 'duplicate', 'proxy_character', 'separate')
KEY_PATH = {'rotation_deg': 'rotation_euler', 'data.lens': 'data.lens'}      # a keyframe operation's path → the channel it keys
MAY_MAKE = ('object.exists', 'object.count', 'camera.exists', 'output.camera', 'photo.missing')
PER_OBJECT = ('photo.object',)       # one failure per object (round 6): each repaired on its own, with its own attempts
GROUP_LAST = {'photo.missing': 'photo.object'}     # held back while any of these per-object failures is open
FIRST = ('photo.mirrored',)          # while the layout is mirrored, no other judged failure of its stage is diagnosed
JUDGED = ('photo.',)
SETTLEABLE = ('photo.object', 'photo.camera')     # judged findings a second opinion may settle as noise (round 10)
# Round 10 ablation (the user: 「裁剪掉不能提高成功率的复杂机制」): mechanisms that cfg['ablate'] can switch off, one by one, to
# measure what each is worth. Off, the loop behaves as if the mechanism had never been written.
ABLATABLE = {
    'gates': 'the measured stage gates (object, geometry, camera, animation, output): off, only the photo look is a check, made every time',
    'reflection': 'the Reflection form and its checks: off, a repair needs only a plan (touch defaults to the failure\'s objects)',
    'minimality': 'the minimality rule (NON_MINIMAL rollback when a typed minimal repair was suggested)',
    'outside': 'the outside-touch rule (OUTSIDE_TOUCH rollback when a repair changes what it did not declare)',
    'regression': 'the regression rule (rollback when something that passed fails, or a new failure appears)',
    'mirror': 'photo.mirrored and its mirror_layout repair',
    'suggest': 'measured suggestions from the reviewer\'s photo boxes (suggest: one transform or recipe)',
    'second_opinion': 'settle/confirm a stuck judged finding by fresh looks',
    'noise': 'the look-noise rule (judged flips on untouched objects are not new failures)',
    'amend': 'the amendment path (AMENDABLE state, op amend)',
}
SETTLE_ON = ('REPEATED_SIGNATURE', 'NO_IMPROVEMENT', 'ATTEMPTS_EXHAUSTED')                 # checks a model judged by looking: evidence, never a measurement (a Diagnosis on them stays a guess)
SCENE = 'scene'                      # in `touch`: the scene's own settings (render, frames, world, data-blocks that are not objects)
ERROR_CLASSES = ('understanding', 'operation', 'acceptance_criteria')
REFLECTION_FIELDS = ('stage', 'error_class', 'evidence', 'alternatives', 'history', 'local', 'may_break', 'next_check', 'touch')
TERMINAL = ('DONE', 'BLOCKED', 'CANCELLED', 'FAILED')
# what a failing check most likely means, by key: (rule, class, text). The text is a hypothesis, the measure is the fact.
CAUSES = {
    'photo.object': ('looks_wrong', 'understanding', "a fresh model, comparing the render with the photo, sees this object another shape, size, place or turn than in the photo (its words are in the evidence; a suggestion, when there is one, is measured from the box it drew in the photo). It is a judgement: if the specification put the object there, the specification may be what is wrong"),
    'photo.missing': ('missing_in_scene', 'understanding', 'the photo shows an object of furniture or appliance size that nothing in the scene stands for (or an object of the specification was never built): make it, or correct the specification so that it has it'),
    'photo.mirrored': ('mirrored', 'understanding', "the layout is built with the wrong handedness: objects that are left in the photo are right in the scene. "
                       "One operation sets it right: mirror_layout about the camera's vertical plane (touch: [\"scene\"]); the specification's positions are "
                       "mirrored with it, as an amendment (only your own estimates may change)"),
    'photo.camera': ('viewpoint', 'understanding', "the camera's height, angle or field of view is not the photo's, as a fresh model sees it"),
    'photo.looked': ('not_looked', 'acceptance_criteria', 'the photo could not be compared (no model to look, or the look failed): nothing in the scene is known to be wrong; escalate'),
    'object.exists': ('missing', 'operation', 'an object the specification names is not in the scene (deleted, renamed away from its uid, or never made)'),
    'object.count': ('count', 'operation', 'objects were added or removed after the scene was built'),
    'object.type': ('type', 'understanding', 'the object was made as another kind than specified'),
    'object.hierarchy': ('parent', 'operation', 'the object was re-parented or its parent link was cleared'),
    'object.position': ('moved', 'operation', 'the object was moved after it was placed'),
    'object.size': ('scaled', 'operation', 'the object was scaled or its mesh was edited'),
    'object.facing': ('turned', 'operation', 'the object was rotated about the vertical away from what it should face'),
    'object.rotation': ('turned', 'operation', 'the object was rotated'),
    'object.on_ground': ('lifted', 'operation', 'the object was moved along Z'),
    'object.relation': ('relation', 'operation', 'one of the two objects was moved'),
    'geometry.constraint_conflict': ('constraint', 'operation', 'a constraint was added that is invalid or fights one the scene needs'),
    'geometry.constraint_expected': ('constraint_missing', 'operation', 'a constraint the specification expects was removed, muted or retargeted'),
    'geometry.material': ('asset', 'operation', 'a material uses an image whose file is not where the scene says'),
    'geometry.penetration': ('penetration', 'operation', 'two objects were placed into each other'),
    'geometry.overlap': ('penetration', 'operation', 'two objects overlap'),
    'geometry.below_ground': ('lifted', 'operation', 'an object lies below the ground'),
    'geometry.non_manifold': ('mesh', 'operation', 'the mesh has loose, open or non-manifold parts'),
    'geometry.normals': ('normals', 'operation', 'the faces of a closed mesh point inwards'),
    'camera.exists': ('camera', 'operation', 'the scene camera is missing or another object is the active camera'),
    'camera.lens': ('lens', 'operation', 'the focal length was changed'),
    'camera.in_frame': ('framing', 'operation', 'the lens, the position or the aim of the camera cuts the subject off'),
    'camera.visible': ('occluded', 'operation', 'another object stands between the camera and the subject'),
    'camera.occlusion_order': ('order', 'operation', 'the objects were placed in the wrong depth order for this camera'),
    'camera.aim': ('aim', 'operation', 'something else than the specified target steers the camera'),
    'camera.path_jerk': ('jump', 'operation', 'a keyframe or path point of the camera is out of line'),
    'animation.discontinuity': ('jump', 'operation', 'a keyframe is off the line between its neighbours'),
    'animation.moving': ('still', 'operation', 'keyframes that move the object are missing or flat'),
    'animation.drift': ('drift', 'operation', 'an object that should stand still has keys, a constraint or a parent that moves it'),
    'animation.penetration': ('collision', 'operation', 'two objects run into each other during the motion'),
    'animation.camera_shake': ('shake', 'operation', 'the camera rotation alternates between keys'),
    'animation.keyframes': ('key', 'operation', 'an expected keyframe is missing or has another value'),
    'output.resolution': ('setting', 'operation', 'a render setting differs from the specification'),
    'output.fps': ('setting', 'operation', 'a render setting differs from the specification'),
    'output.frames': ('setting', 'operation', 'the frame range differs from the specification'),
    'output.engine': ('setting', 'operation', 'a render setting differs from the specification'),
    'output.format': ('setting', 'operation', 'a render setting differs from the specification'),
    'output.passes': ('setting', 'operation', 'a render pass is switched differently from the specification'),
    'output.camera': ('camera', 'operation', 'the scene has no camera to render from'),
    'output.external_assets': ('asset', 'operation', 'a file path in the scene points to a file that is not there'),
    'output.package': ('package', 'operation', 'the exported Geometry Package does not pass its own validation'),
}


class LoopError(RuntimeError):
    def __init__(self, code, message, detail=None):
        super().__init__(f'{code}: {message}')
        self.code, self.detail = code, detail or {}


class Stopped(Exception):
    """The caller told the loop to stop (a cancel, an interrupt): the state on disk is whole."""


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def write_whole(path, value):
    path = Path(path)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with open(tmp, 'w') as f:
        f.write(value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False, default=str))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


# ---- Blender, one process per call -----------------------------------------------------------------------------------------
class Backend:
    """The Blender plugin's ops/scene_step.py in a headless Blender (CPU only, a state directory of the run's own)."""

    def __init__(self, cfg, root, on_child=None):
        self.blender = str(cfg.get('blender') or shutil.which('blender') or Path.home() / '.local/bin/blender')
        plugin = Path(cfg['plugin'])
        self.script = plugin / 'ops' / 'scene_step.py'
        self.addon_parent = cfg.get('addon_parent') or str(plugin / 'source' / 'blender' / 'addon')
        self.root = Path(root)
        self.on_child = on_child or (lambda process: None)
        self.env = cfg.get('blender_env') or {}

    def versions(self):
        manifest = read_json(Path(self.addon_parent).parent / 'release-manifest.json') or read_json(Path(self.addon_parent).parent.parent.parent / 'release-manifest.json') or {}
        return {'blender_plugin': f'{manifest.get("version")}-{str(manifest.get("digest"))[:16]}' if manifest else f'source:{self.addon_parent}'}

    def call(self, request, timeout, tag):
        calls = self.root / 'calls'
        calls.mkdir(parents=True, exist_ok=True)
        req, res, log = calls / f'{tag}.request.json', calls / f'{tag}.result.json', calls / f'{tag}.log'
        res.unlink(missing_ok=True)
        write_whole(req, request)
        env = {**os.environ, 'CUDA_VISIBLE_DEVICES': '', 'NVIDIA_VISIBLE_DEVICES': 'void', 'LIBGL_ALWAYS_SOFTWARE': '1', 'GALLIUM_DRIVER': 'llvmpipe',
               'OBB_STATE_DIR': str(self.root / 'blender-state'), 'HOME': str(self.root / 'blender-home'), **self.env}
        for name in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'OBB_PORT', 'OBB_ALLOW_BACKGROUND'):
            env.pop(name, None)                 # headless, and never a bridge: this Blender talks to nobody
        (self.root / 'blender-state').mkdir(exist_ok=True)
        (self.root / 'blender-home').mkdir(exist_ok=True)
        argv = [self.blender, '-b', '--factory-startup', '--python', str(self.script), '--', '--request', str(req), '--result', str(res),
                '--addon-parent', str(self.addon_parent)]
        started = time.time()
        with open(log, 'w') as out:
            process = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True)
            write_whole(self.root / 'child.json', {'pid': process.pid, 'tag': tag, 'op': request.get('op'), 'started': now()})
            self.on_child(process)
            try:
                code = process.wait(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                code = process.wait()
            finally:
                self.on_child(None)
                (self.root / 'child.json').unlink(missing_ok=True)
        seconds = round(time.time() - started, 2)
        result = read_json(res)
        if timed_out:
            return None, {'code': 'TIMEOUT', 'message': f'Blender did not answer within {round(timeout)} s and was stopped', 'seconds': seconds, 'log': str(log)}
        if result is None or code != 0 or not result.get('ok'):
            why = (result or {}).get('error') or {}
            return None, {'code': 'BLENDER_LOST' if result is None else why.get('code', 'STEP_FAILED'), 'exit': code,
                          'message': why.get('message') or (f'Blender ended by signal {-code}' if code < 0 else f'Blender exit {code} without a result'),
                          'seconds': seconds, 'log': str(log)}
        result['seconds'] = seconds
        return result, None


# ---- gate results as an index of checks ---------------------------------------------------------------------------------
def checks_of(gates):
    """Every check of a gates result, flat: {id, gate, key, uid, pass, measure, say, objects, evidence, repair}. id =
    key|uid: a failing check is one object's (its first), a passing one lists every object it holds for."""
    out = []
    for g in (gates or {}).get('gates') or []:
        for c in g.get('checks') or []:
            objects = [u for u in c.get('objects') or [] if u]
            base = {'gate': g['gate'], 'key': c['key'], 'pass': c.get('pass'), 'measure': c.get('measure'), 'say': c.get('say'),
                    'objects': objects, 'evidence': c.get('evidence') or [], 'repair': c.get('repair')}
            if c.get('pass') is True:
                for u in objects or ['-']:
                    out.append({**base, 'id': f'{c["key"]}|{u}', 'uid': None if u == '-' else u})
            else:
                u = objects[0] if objects else '-'
                out.append({**base, 'id': f'{c["key"]}|{u}', 'uid': None if u == '-' else u})
    return out


def verdicts(checks):
    """{id: True | False | None}: False wins over None wins over True when several checks share an id."""
    out = {}
    for c in checks:
        have = out.get(c['id'], True)
        out[c['id']] = False if (have is False or c['pass'] is False) else None if (have is None or c['pass'] is None) else True
    return out


def number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def badness(check):
    """How far a failing check is from its threshold (0 = at it). Not a number → 1: failing, of unknown size."""
    m = check.get('measure') or {}
    value, limit = number(m.get('value')), m.get('threshold')
    if value is None:
        return 1.0
    if isinstance(limit, (list, tuple)) and len(limit) == 2 and all(number(x) is not None for x in limit):
        return max(float(limit[0]) - value, value - float(limit[1]), 0.0)
    limit = number(limit)
    return abs(value - limit) if limit is not None else 1.0


def bucket(v):
    v = number(v) if not isinstance(v, str) else v
    if isinstance(v, float):
        return float(f'{v:.2g}')
    return v if isinstance(v, str) else None


def outside_findings(state):
    """The run's own files as they are now, against what the run read or wrote: [{what, path, expected_sha256, found_sha256}].
    Read-only: the tool calls it on every answer too."""
    sc = state.get('scene') or {}
    out = []

    def sha(p):
        return sha256_file(p) if p and Path(p).is_file() else None
    if sc.get('input') and not sc['input'].get('new') and sc['input'].get('sha256'):
        here = sha(sc['input']['path'])
        if here != sc['input']['sha256']:
            out.append({'what': 'input', 'path': sc['input']['path'], 'expected_sha256': sc['input']['sha256'], 'found_sha256': here,
                        'note': 'the scene file the run was given changed after it was read: the run goes on from its own copy'})
    if sc.get('export'):
        final = state.get('final') or {}
        expected = final.get('sha256') if final.get('blend') else sc.get('export_before')
        here = sha(sc['export'])
        if here != expected:
            out.append({'what': 'output', 'path': sc['export'], 'expected_sha256': expected, 'found_sha256': here,
                        'note': 'the run did not write this file (or not this content): it is not the run\'s result; the loop\'s own copy is ' +
                                str((state.get('head') or {}).get('blend'))})
    given = (state.get('spec') or {}).get('given')
    if given and given.get('path'):
        here = sha(given['path'])
        if here != given.get('sha256'):
            out.append({'what': 'spec', 'path': given['path'], 'expected_sha256': given.get('sha256'), 'found_sha256': here,
                        'note': 'the specification file the run was given changed beside the run: the run holds its own copy; a change counts only through op "amend"'})
    for p in state.get('packages') or []:
        m = Path(p['path']) / 'manifest.json'
        here = sha(m)
        if here != p.get('manifest_sha256'):
            out.append({'what': 'package', 'path': str(m), 'expected_sha256': p.get('manifest_sha256'), 'found_sha256': here,
                        'note': 'the package is not the one the export wrote: it is not accepted'})
    return out


def evidence_frames(d):
    """The frames a diagnosis's evidence names (the jump, the key, the reversals): where a key repair is expected to work."""
    out = []
    for e in d.get('evidence') or []:
        for det in e.get('detail') or []:
            if not isinstance(det, dict):
                continue
            for k in ('frame', 'from_frame', 'key_frame'):
                if isinstance(det.get(k), (int, float)):
                    out.append(float(det[k]))
            for k in ('frames',):
                if isinstance(det.get(k), list):
                    out += [float(x) for x in det[k] if isinstance(x, (int, float))]
            for sk in det.get('stray_keys') or []:
                out += [float(x) for x in sk.get('frames') or [] if isinstance(x, (int, float))]
    return sorted(set(out))


def base_key(key):
    """The gate key of a node key: photo.object#<uid> -> photo.object."""
    return str(key).split('#', 1)[0]


def node_key_of(check):
    """The node a failing check belongs to: its key, or key#uid for a key judged per object."""
    if check['key'] in PER_OBJECT and check.get('uid'):
        return f'{check["key"]}#{check["uid"]}'
    return check['key']


def in_node(check_id, key):
    """Does a check id (key|uid) belong to the node `key` (a gate key, or key#uid)?"""
    base, _, uid = str(key).partition('#')
    k, _, u = str(check_id).partition('|')
    return k == base and (not uid or u == uid)


def signature(stage, key, failing):
    """The identity of a failure: stage, key, the objects, the measures in coarse buckets."""
    rows = sorted([c['uid'] or '-', (c.get('measure') or {}).get('metric'), bucket((c.get('measure') or {}).get('value'))] for c in failing)
    return sha256_text(canonical([stage, key, rows]))[:16]


# ---- the loop -------------------------------------------------------------------------------------------------------------
class Loop:
    def __init__(self, root, cfg=None, backend=None, clock=time.time):
        self.root = Path(root)
        self.cfg = cfg or {}
        self.clock = clock
        self.state = read_json(self.root / 'run.json')
        self.backend = backend or (Backend(self.cfg, self.root) if self.cfg.get('plugin') else None)
        self._evals = {}

    # ---- files ------------------------------------------------------------------------------------------------------------
    def off(self, mechanism):
        """Is this mechanism switched off (round 10 ablation, cfg ablate)?"""
        return mechanism in set(self.cfg.get('ablate') or [])

    @property
    def work(self):
        return self.root / 'work'

    def save(self):
        self.state['updated'] = now()
        write_whole(self.root / 'run.json', self.state)

    def record(self, kind, body, stage=None, node=None, attempt=None, uids=None, ids=None, step=None):
        s = self.state
        s['seq']['record'] += 1
        head = step if step is not None else (s.get('head') or {})
        row = {'schema': RECORD_SCHEMA, 'seq': s['seq']['record'], 'at': now(), 'kind': kind, 'run': s['run'], 'mission': s.get('mission'),
               'stage': stage, 'node': node, 'attempt': attempt, 'scene': {'name': s['scene']['name'], 'step': head.get('step'), 'snapshot': head.get('snapshot')},
               'uids': sorted(set(uids or [])), 'ids': ids or {}, 'versions': s['versions'], 'body': body}
        with open(self.root / 'records.jsonl', 'a') as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + '\n')
            f.flush()
            os.fsync(f.fileno())
        return row['seq']

    def records(self, kind=None):
        out = []
        try:
            with open(self.root / 'records.jsonl') as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if kind is None or row.get('kind') == kind:
                        out.append(row)
        except OSError:
            pass
        return out

    # ---- creation ----------------------------------------------------------------------------------------------------------
    @classmethod
    def create(cls, root, blend, gate_spec, scene_spec=None, cfg=None, backend=None, bounds=None, mission=None, ids=None, clock=time.time, new=False):
        """A run on an existing scene file (`blend`), or with new=True the run that BUILDS the scene `blend` names: it
        starts from an empty scene, takes build edits until it is told the scene is built, and then goes on as any run."""
        root = Path(root)
        blend = Path(blend).resolve()
        if (root / 'run.json').exists():
            loop = cls(root, cfg, backend, clock)
            if loop.state['scene']['input']['path'] != str(blend):
                raise LoopError('RUN_EXISTS', f'{root} already holds the run of {loop.state["scene"]["input"]["path"]}')
            return loop
        if new:
            if blend.exists():
                raise LoopError('INVALID_INPUT', f'{blend} exists already: a scene that is there is repaired (start with blend), not built over')
            blend.parent.mkdir(parents=True, exist_ok=True)
        elif not blend.is_file():
            raise LoopError('INVALID_INPUT', f'{blend} is not a file')
        for d in ('work', 'spec', 'evals', 'inbox', 'answers', 'calls'):
            (root / d).mkdir(parents=True, exist_ok=True)
        # the work folder mirrors the scene's own folder by links, so a step file there names the same relative files
        for entry in sorted(blend.parent.iterdir()):
            link = root / 'work' / entry.name
            if entry.suffix not in ('.blend', '.blend1') and not link.exists() and not entry.name.startswith('.'):
                link.symlink_to(entry.resolve(), target_is_directory=entry.is_dir())
        write_whole(root / 'spec' / 'gate-spec.json', gate_spec)
        if scene_spec is not None:
            write_whole(root / 'spec' / 'scene-spec.json', scene_spec)
        loop = cls(root, cfg, backend, clock)
        t = clock()
        b = {**BOUNDS, **(bounds or {})}
        loop.state = {
            'schema': SCHEMA, 'run': f'run_{sha256_text(str(root) + str(t))[:12]}', 'mission': mission, 'engine': VERSION, 'created': now(),
            'scene': {'name': str(gate_spec.get('scene') or blend.stem), 'input': {'path': str(blend), 'sha256': None if new else sha256_file(blend), 'new': bool(new)},
                      'export': str(blend) if new else str(blend.with_name(blend.stem + '.repaired.blend')),
                      'files': files_beside(blend, exclude=reference_paths(scene_spec)), 'files_exclude': reference_paths(scene_spec)},
            'outside_edits': [],
            'phase': 'BUILD' if new else 'REPAIR', 'build': {'edits': 0, 'refusals': 0},
            'spec': {'gate_spec_sha256': sha256_text(canonical(gate_spec)), 'scene_spec_sha256': sha256_text(canonical(scene_spec)) if scene_spec is not None else None,
                     'gate_spec_file': str(root / 'spec' / 'gate-spec.json'), 'scene_spec_file': str(root / 'spec' / 'scene-spec.json') if scene_spec is not None else None},
            'stages': [{'id': name, 'gates': list(gates)} for name, gates in STAGES],
            'status': 'RUNNING', 'why': None, 'head': None, 'steps': [], 'evals': {}, 'nodes': {}, 'stage_commits': {}, 'diagnoses': {},
            'pending': None, 'in_flight': None, 'seq': {'record': 0, 'eval': 0, 'attempt': 0, 'answered': 0},
            'budget': {'started': t, 'deadline': t + b['run_s']}, 'bounds': b, 'lineage': [], 'lineage_inputs': [],
            'versions': {'engine': VERSION, **(loop.backend.versions() if hasattr(loop.backend, 'versions') else {})}, 'ids': ids or {},
        }
        export = Path(loop.state['scene']['export'])
        loop.state['scene']['export_before'] = sha256_file(export) if export.is_file() else None
        loop.save()
        return loop

    def spec(self):
        return read_json(self.state['spec']['gate_spec_file'])

    # ---- OBSERVE / EVALUATE ---------------------------------------------------------------------------------------------
    def open_scene(self):
        s = self.state
        if s['head']:
            return
        out = self.work / 'step-0000.blend'
        if s['scene']['input'].get('new'):
            res, problem = self.backend.call({'op': 'new', 'out': str(out), 'state_out': str(self.work / 'step-0000.state.json')}, s['bounds']['observe_s'], 'new')
        else:
            res, problem = self.backend.call({'op': 'open', 'blend': s['scene']['input']['path'], 'out': str(out), 'state_out': str(self.work / 'step-0000.state.json'),
                                              'same_paths': True}, s['bounds']['observe_s'], 'open')
        if problem:
            raise LoopError(problem['code'], f'the scene could not be opened: {problem["message"]}', problem)
        s['versions'].update({'blender': res.get('blender'), 'addon': res.get('addon')})
        step = {'step': 0, 'blend': str(out), 'sha256': res['out_sha256'], 'snapshot': res['snapshot_sha256'], 'state_file': str(self.work / 'step-0000.state.json'),
                'from_step': None, 'attempt': None, 'kind': 'open', 'committed': now()}
        s['steps'].append(step)
        s['head'] = {k: step[k] for k in ('step', 'blend', 'sha256', 'snapshot', 'state_file')}
        s['lineage'].append(res['snapshot_sha256'])
        s['lineage_inputs'] = [res.get('input_snapshot_sha256') or res['snapshot_sha256']]
        # what the scene is whatever is done to it or beside it: the set of its objects' uids (a uid survives a rename,
        # an edit, a save; the snapshot does not survive a texture appearing next to the file)
        s['scene']['identity'] = scene_identity(res['names']) if res.get('names') else None      # an empty scene is no scene yet
        self.record('open', {'input': s['scene']['input'], 'step': step, 'objects': res.get('objects'), 'identity': res.get('identity'),
                             'spec': s['spec']}, uids=[], ids=s.get('ids'))
        self.save()

    def evaluate(self, blend, step, diff_from=None, state_out=None, tag=None, spec=None):
        """Measure a file: (eval, problem). The whole result is kept in evals/<id>.json; the index holds what decides."""
        s = self.state
        s['seq']['eval'] += 1
        eid = f'E{s["seq"]["eval"]:04d}'
        gspec = spec if spec is not None else self.spec()
        photo = (gspec or {}).get('photo')
        request = {'op': 'observe', 'blend': str(blend), 'spec': gspec, 'graph': True, **({'diff_from': diff_from} if diff_from else {}),
                   **({'state_out': state_out} if state_out else {})}
        if photo:
            # the camera's picture, made only when every measured gate passes (scene_step.py observe {look})
            request['look'] = {'size': photo['size'], 'frame': photo.get('frame'), 'out': str(self.root / 'looks' / f'{eid}.png'),
                               'when': 'always' if self.off('gates') else 'gates_pass'}
        res, problem = self.backend.call(request, s['bounds']['observe_s'], tag or f'observe-{eid}')
        if problem:
            return None, problem
        if self.off('gates') and res.get('gates'):
            res['gates'] = {'gates': [], 'signals': [], 'pass': True, 'failed': [], 'ablated': 'gates'}
        if photo:
            self.photo_gate(res, eid, gspec, str(blend))
        path = self.root / 'evals' / f'{eid}.json'
        write_whole(path, res)
        ev = {'id': eid, 'file': str(path), 'step': step, 'snapshot': res['snapshot_sha256'], 'pass': (res.get('gates') or {}).get('pass'),
              'failed': (res.get('gates') or {}).get('failed') or [], 'at': now()}
        s['evals'][eid] = ev
        self._evals[eid] = res
        return ev, None

    def eval_result(self, eid):
        if eid not in self._evals:
            self._evals[eid] = read_json(self.state['evals'][eid]['file']) or {}
        return self._evals[eid]

    # ---- the photo stage (round 8): a fresh model looks; the loop keeps what it said as checks ----------------------------
    def photo_gate(self, res, eid, gspec, blend):
        """Add the `photo` gate to an observation: not looked (an earlier gate fails, no model is configured, the look
        failed), or a fresh model's judgement of the render beside the photo as checks, with measured suggestions."""
        import scene_look as sk
        photo = gspec['photo']
        snap = res.get('snapshot_sha256')
        lk = res.get('look') or {}
        stage = str(gspec.get('stage') or 'final')
        if not lk.get('rendered'):
            g = sk.not_looked(snap, lk.get('why') or 'the scene could not be rendered through its camera')
        elif not self.cfg.get('look'):
            g = sk.not_looked(snap, 'no model is configured to look at the photo (look in the loop configuration): the photo stage cannot pass here')
        else:
            looks = self.root / 'looks'
            looks.mkdir(exist_ok=True)
            try:
                photo_sha = sha256_file(photo['image'])
            except OSError:
                photo_sha = None
            labels = sorted([u, str(r.get('spec_id'))] for u, r in (lk.get('objects') or {}).items())
            key = sha256_text(canonical([snap, photo_sha, sk.rubric_sha(), labels, lk.get('missing'), photo.get('size'),
                                         {k: v for k, v in self.cfg['look'].items() if k in ('model', 'fallback', 'seeing')}]))[:24]
            index = read_json(looks / 'index.json') or {}
            rec = read_json(index[key]) if key in index else None
            if rec is None:
                ids = {**(self.state.get('ids') or {}), **((self.state.get('in_flight') or {}).get('ids') or {})}
                rec = sk.look(self.cfg['look'], ids, photo['image'], lk['png'], lk, gspec.get('objects'), looks, eid, camera_uid=(lk.get('camera') or {}).get('uid'))
                rec['key'] = key
                write_whole(looks / f'{eid}.json', rec)
                if rec.get('answer') is not None:
                    index[key] = str(looks / f'{eid}.json')
                    write_whole(looks / 'index.json', index)
            if rec.get('error') or rec.get('answer') is None:
                g = sk.not_looked(snap, 'the photo could not be looked at: ' + str(rec.get('error'))[:300])
            else:
                checks, boxes, shape = sk.checks(rec['answer'], lk, photo['size'], (lk.get('camera') or {}).get('uid'))
                if not self.off('mirror'):
                    checks.append(sk.mirror_check(rec['answer'], lk, photo['size'], (lk.get('camera') or {}).get('uid')))
                failing = {c['objects'][0] for c in checks if c['key'] == 'photo.object' and c['pass'] is False}
                want = {u: b for u, b in boxes.items() if u in failing}
                if (want or set(shape) & failing) and not self.off('suggest'):
                    sres, problem = self.backend.call({'op': 'suggest', 'blend': blend, 'spec': gspec, 'size': photo['size'], 'frame': photo.get('frame'),
                                                       'boxes': want, 'shape': sorted(set(shape) & failing)}, self.state['bounds']['observe_s'], f'suggest-{eid}')
                    for c in checks:
                        row = ((sres or {}).get('suggestions') or {}).get((c.get('objects') or [None])[0]) if c['key'] == 'photo.object' and c['pass'] is False else None
                        if row:
                            c['evidence'][0]['measured_from_box'] = {k: row.get(k) for k in ('why', 'target', 'photo_box', 'scene_box', 'hidden', 'target_refused') if row.get(k) is not None}
                            if row.get('repair'):
                                c['repair'] = row['repair']
                    if problem:
                        checks[0].setdefault('evidence', [{}])[0]['suggest_error'] = problem.get('message')
                g = sk.gate(checks, snap, stage)
                g['look'] = {'record': index.get(key) or str(looks / f'{eid}.json'), 'model': rec.get('model'), 'why_model': rec.get('why_model'),
                             'session': rec.get('session'), 'rubric': rec.get('rubric'), 'composite': (rec.get('composite') or {}).get('path'), 'reused': key in index and
                             index[key] != str(looks / f'{eid}.json')}
        g['stage'] = stage
        gates = res.setdefault('gates', {'gates': [], 'signals': [], 'pass': True, 'failed': []})
        gates['gates'] = [x for x in gates.get('gates') or [] if x.get('gate') != 'photo'] + [g]
        verdicts = [x['pass'] for x in gates['gates']]
        gates['pass'] = False if False in verdicts else None if None in verdicts else True
        gates['failed'] = sorted({k for x in gates['gates'] for k in x.get('failed') or []})
        gates['signals'] = [x for x in gates.get('signals') or [] if not str(x.get('key', '')).endswith('.photo')] + [sk.signal(str(gspec.get('scene') or self.state['scene']['name']), g)]

    def second_opinion(self, node):
        """('noise' | 'confirmed' | None, evidence): two fresh looks at the one object of a judged finding (a third
        when they split); noise when the majority sees no problem of severity >= 2, confirmed when it does. None: no
        second opinion could be had (no look at the head step, the object not judged, a node settled twice already)."""
        import scene_look as sk
        if node.get('settles', 0) >= 2:
            return None, {'why': 'settled twice already: a finding that keeps coming back is a person\'s'}
        head = self.state.get('head') or {}
        if not head.get('eval') or not self.looked(head['eval']):
            return None, {'why': 'no look at the head step'}
        res = self.eval_result(head['eval'])
        lk = res.get('look') or {}
        gspec = self.spec() or {}
        photo = gspec.get('photo') or {}
        key = base_key(node['gate_key'])
        uid = str(node['gate_key']).partition('#')[2]
        if key == 'photo.camera':
            only, crop = 'CAMERA', None
        else:
            only = next((l for l, u, _ in sk.labels_of(lk) if u == uid), None)
            # the whole picture, not a close-up: a close-up hides where an object stands and how large it is beside the
            # others (Test A round 10 run 8 settled "the ironing board stands far right" from close-ups); only a finding
            # that is all about shape is looked at close up
            kinds = {p.get('kind') for c in self.failing(head['eval']).get((node['stage'], node['gate_key'])) or []
                     for e in c.get('evidence') or [] for p in e.get('problems') or [] if (p.get('severity') or 0) >= sk.FAIL_AT}
            crop = ((lk.get('objects') or {}).get(uid) or {}).get('whole_box') if kinds == {'shape'} else None
            if not only:
                return None, {'why': 'the object is not judged in the look'}
        looks = []
        for n in range(3):
            if n == 2 and len({x['severe'] for x in looks if x['severe'] is not None}) < 2:
                break
            tag = f'second-{head["step"]:04d}-{key.split(".")[1]}-{uid[:8] or "scene"}-{n}'
            rec = sk.look(self.cfg['look'], self.state.get('ids') or {}, photo['image'], lk['png'], lk, gspec.get('objects'), self.root / 'looks', tag,
                          camera_uid=(lk.get('camera') or {}).get('uid'), crop=crop, only=only)
            write_whole(self.root / 'looks' / f'{tag}.json', rec)
            sev = sk.second_opinion(rec, only) if not rec.get('error') else None
            looks.append({'look': str(self.root / 'looks' / f'{tag}.json'), 'severity': sev, 'severe': None if sev is None else sev >= sk.FAIL_AT,
                          'seconds': rec.get('seconds'), 'error': rec.get('error')})
        votes = [x['severe'] for x in looks if x['severe'] is not None]
        evidence = {'label': only, 'looks': looks}
        if len(votes) < 2:
            return None, {**evidence, 'why': 'fewer than two looks judged it'}
        if sum(votes) * 2 > len(votes):
            return 'confirmed', evidence
        if sum(votes) * 2 < len(votes):
            return 'noise', evidence
        return None, {**evidence, 'why': 'the looks split'}

    def look_failed(self, eid):
        """Did the look at this evaluation fail for a reason that is not the scene's (the host, the model)?"""
        for g in (self.eval_result(eid).get('gates') or {}).get('gates') or []:
            if g.get('gate') == 'photo':
                return any(c['key'] == 'photo.looked' and str(c.get('say') or '').startswith('the photo could not be looked at') for c in g.get('checks') or [])
        return False

    def looked(self, eid):
        """Did a model judge the scene at this evaluation (or is the photo gate only 'not looked', or absent)?"""
        for g in (self.eval_result(eid).get('gates') or {}).get('gates') or []:
            if g.get('gate') == 'photo':
                return not any(c['key'] == 'photo.looked' for c in g.get('checks') or [])
        return False

    def mirror_spec(self, res):
        """({scene, gate, changed, about}, None) or (None, why): the specification mirrored with the layout, about the
        camera's vertical plane as the last look measured it, held to the amendment rules (only the writer's own
        estimates may change; a "user" position refuses the mirror)."""
        import scene_spec as sspec
        s = self.state
        old = read_json(s['spec']['scene_spec_file']) if s['spec'].get('scene_spec_file') else None
        if old is None:
            return None, 'mirror_layout needs the run\'s Scene Specification (it is mirrored with the scene): this run has none'
        if len(s.get('amendments') or []) >= s['bounds']['amendments']:
            return None, f'{len(s["amendments"])} amendments were made in this run, the most there may be: the mirror (which amends the specification) is for a person'
        cam = (res.get('look') or {}).get('camera') or {}
        if not cam.get('location') or not cam.get('right'):
            return None, 'mirror_layout needs the camera as the last look measured it, and there is no look at this step'
        new = sspec.mirrored(old, cam['location'], cam['right'])
        if old.get('reference') is not None:
            new['reference'] = old['reference']
        check = sspec.amendment_check(old, new)
        if not check['ok']:
            return None, 'the mirrored specification is not an amendment the writer may make: ' + '; '.join(check['problems'])[:600]
        gate = sspec.to_gate_spec(new)
        if (self.spec() or {}).get('photo'):
            gate['photo'] = self.spec()['photo']
        return {'scene': new, 'gate': gate, 'changed': check['changed'][:40], 'about': {'point': cam['location'], 'normal': cam['right']}}, None

    def commit_spec(self, after, f, vseq):
        """The specification that came with a committed repair (the mirror) is the one in force from now: an amendment."""
        s = self.state
        n = len(s.get('amendments') or []) + 1
        scene_file, gate_file = self.root / 'spec' / f'scene-spec.a{n}.json', self.root / 'spec' / f'gate-spec.a{n}.json'
        write_whole(scene_file, after['scene'])
        write_whole(gate_file, after['gate'])
        before = {k: s['spec'][k] for k in ('gate_spec_file', 'gate_spec_sha256', 'scene_spec_file', 'scene_spec_sha256')}
        s['spec'].update({'gate_spec_file': str(gate_file), 'gate_spec_sha256': sha256_text(canonical(after['gate'])),
                          'scene_spec_file': str(scene_file), 'scene_spec_sha256': sha256_text(canonical(after['scene']))})
        amendment = {'n': n, 'kind': 'mirror', 'failure_id': f['failure_id'], 'node': f['node'], 'attempt': f['attempt'], 'verification': vseq,
                     'changed': after['changed'], 'about': after.get('about'), 'before': before, 'after': {k: s['spec'][k] for k in before},
                     'reason': 'mirror_layout: the layout and the specification mirrored together'}
        s.setdefault('amendments', []).append(amendment)
        self.record('amendment', amendment, stage=f['stage'], node=f['node'], attempt=f['attempt'], ids=f['ids'])

    def evidence_look(self, d):
        """(supported, detail): what a fresh look at the photo says about a framing or occlusion clause the writer wants
        to amend (round 9). in_frame: the photo itself cuts the object (its box in the photo touches the picture's edge,
        or it is not in the photo). visible / occlusion_order: the reviewer sees no occlusion problem of severity 2+ on
        the object (the photo shows it hidden as the scene does)."""
        import scene_look as sk
        gspec = self.spec() or {}
        photo = gspec.get('photo')
        if not self.cfg.get('look'):
            return False, {'why': 'no model is configured to look at the photo, so the clause cannot be checked against it'}
        head = self.state['head']
        tag = f'amend-{self.state["seq"]["answered"] + 1:06d}'
        (self.root / 'looks').mkdir(exist_ok=True)
        res, problem = self.backend.call({'op': 'observe', 'blend': head['blend'], 'spec': gspec,
                                          'look': {'size': photo['size'], 'frame': photo.get('frame'), 'out': str(self.root / 'looks' / f'{tag}.png'), 'when': 'always'}},
                                         self.state['bounds']['observe_s'], f'look-{tag}')
        lk = (res or {}).get('look') or {}
        if problem or not lk.get('rendered'):
            return False, {'why': f'the scene could not be rendered for the look: {(problem or {}).get("message") or lk.get("why")}'}
        ids = {**(self.state.get('ids') or {})}
        rec = sk.look(self.cfg['look'], ids, photo['image'], lk['png'], lk, gspec.get('objects'), self.root / 'looks', tag, camera_uid=(lk.get('camera') or {}).get('uid'))
        write_whole(self.root / 'looks' / f'{tag}.json', rec)
        if rec.get('error') or rec.get('answer') is None:
            return False, {'why': 'the look failed: ' + str(rec.get('error'))[:300], 'look': str(self.root / 'looks' / f'{tag}.json')}
        key = base_key(d['gate_key'])
        cam_uid = (lk.get('camera') or {}).get('uid')
        subjects = list(dict.fromkeys(e['objects'][0] for e in d['evidence'] if e.get('objects') and e['objects'][0] != cam_uid))
        by_uid = {u: l for l, u, _ in sk.labels_of(lk)}
        rows = {str(o.get('label')): o for o in rec['answer'].get('objects') or [] if isinstance(o, dict)}
        w, h = photo['size']
        per = []
        for u in subjects:
            label = by_uid.get(u)
            row = rows.get(label) if label else None
            if row is None:
                per.append({'uid': u, 'supported': False, 'why': 'the look did not judge this object (too small in the render, or a part of another)'})
                continue
            box = sk.to_px(row.get('photo_box'), photo['size'])
            if key == 'camera.in_frame':
                edge = box is None or box[0] <= 0.01 * w or box[2] >= 0.99 * w or box[1] <= 0.01 * h or box[3] >= 0.99 * h
                per.append({'uid': u, 'label': label, 'photo_box': box, 'supported': edge,
                            'why': 'the photo itself cuts it at its edge (or does not show it)' if edge else 'the photo shows it whole: the clause holds in the photo'})
            else:
                occ = [p for p in row.get('problems') or [] if p.get('kind') == 'occlusion' and int(p.get('severity') or 0) >= sk.FAIL_AT]
                per.append({'uid': u, 'label': label, 'supported': not occ,
                            'why': 'the reviewer sees it hidden as the scene hides it' if not occ else 'the reviewer says the occlusion is not the photo\'s: ' + str(occ[0].get('say'))[:160]})
        ok = bool(per) and all(x['supported'] for x in per)
        return ok, {'look': str(self.root / 'looks' / f'{tag}.json'), 'model': rec.get('model'), 'seconds': rec.get('seconds'), 'objects': per}

    def look_noise(self, ids, before_res, after_res, fresh, allowed, scene_changes):
        """Judged failures that appeared after a repair on what the repair could not have changed: an object it did not
        touch whose picture no touched object covers (before or after), the missing list when nothing was removed, the
        viewpoint when the camera was not touched. A model's view of an unchanged thing changed between two looks: that
        is the reviewer's noise, recorded, not a regression."""
        lb, la = (before_res.get('look') or {}).get('objects') or {}, (after_res.get('look') or {}).get('objects') or {}
        touched = set(fresh.get('touched') or []) | set(fresh.get('added') or []) | set(fresh.get('removed') or [])
        boxes = [r['whole_box'] for u in touched for r in (lb.get(u), la.get(u)) if r and r.get('whole_box')]
        cam = ((after_res.get('look') or {}).get('camera') or {}).get('uid')

        def overlap(a, b):
            return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])
        out = []
        for i in ids:
            key, _, uid = i.partition('|')
            if not key.startswith(JUDGED):
                continue
            if key == 'photo.object' and uid not in allowed and uid not in touched:
                mine = [r['whole_box'] for r in (lb.get(uid), la.get(uid)) if r and r.get('whole_box')]
                if not any(overlap(a, b) for a in mine for b in boxes):
                    out.append(i)
            elif key == 'photo.missing' and not fresh.get('removed'):
                out.append(i)
            elif key == 'photo.camera' and cam not in touched and not scene_changes:
                out.append(i)
        return out

    def gate_rows(self, eid):
        """What a record keeps of an evaluation: per gate its verdict and what failed, with the measures."""
        res = self.eval_result(eid)
        rows = []
        for g in (res.get('gates') or {}).get('gates') or []:
            rows.append({'gate': g['gate'], 'pass': g['pass'], 'failed': g.get('failed') or [],
                         'failing': [{'key': c['key'], 'objects': c.get('objects'), 'measure': c.get('measure')} for c in g['checks'] if c.get('pass') is not True][:12]})
        return {'eval': eid, 'snapshot': res.get('snapshot_sha256'), 'pass': (res.get('gates') or {}).get('pass'), 'gates': rows}

    def signals(self, eid):
        """The gates as acceptance signals, keyed by the stage each gate belongs to."""
        res = self.eval_result(eid)
        stage_of = {g: st['id'] for st in self.state['stages'] for g in st['gates']}
        out = []
        for sig in (res.get('gates') or {}).get('signals') or []:
            gate = sig['key'].rsplit('.', 1)[-1]
            out.append({**sig, 'key': f'blender_gate:{self.state["scene"]["name"]}#{stage_of.get(gate, "final")}.{gate}'})
        return out

    def ensure_head_eval(self):
        s = self.state
        head = s['head']
        ev = s['evals'].get(head.get('eval') or '')
        if ev and ev['snapshot'] == head['snapshot'] and Path(ev['file']).is_file():
            # a look that failed (the host or the model, not the scene) is tried again, twice at most per step
            tries = s.setdefault('look_retries', {})
            if not self.look_failed(ev['id']) or tries.get(str(head['step']), 0) >= 2:
                return ev
            tries[str(head['step'])] = tries.get(str(head['step']), 0) + 1
            self.record('look_again', {'step': head['step'], 'try': tries[str(head['step'])], 'eval': ev['id'],
                                       'why': 'the last look at this step failed (host or model): the photo is looked at again'}, ids=s.get('ids'))
        ev, problem = self.evaluate(head['blend'], head['step'], tag=f'observe-step-{head["step"]:04d}')
        if problem:
            ev, problem = self.evaluate(head['blend'], head['step'], tag=f'observe-step-{head["step"]:04d}-again')      # once more: a lost Blender is not the scene's fault
        if problem:
            raise LoopError(problem['code'], f'step {head["step"]} could not be measured: {problem["message"]}', problem)
        if ev['snapshot'] != head['snapshot']:
            raise LoopError('SNAPSHOT_MISMATCH', f'step {head["step"]} reads back as snapshot {ev["snapshot"][:12]}, its record says {head["snapshot"][:12]}')
        head['eval'] = ev['id']
        self.record('evaluate', self.gate_rows(ev['id']), ids=s.get('ids'))
        self.save()
        return ev

    # ---- stages and nodes --------------------------------------------------------------------------------------------------
    def stage_of_key(self, key):
        gate = key.split('.', 1)[0]
        return next((st['id'] for st in self.state['stages'] if gate in st['gates']), None)

    def failing(self, eid):
        """{(stage, key): [failing checks]} of an evaluation; a check that could not be measured is not a pass."""
        out = {}
        for c in checks_of(self.eval_result(eid).get('gates')):
            if c['pass'] is not True:
                stage = self.stage_of_key(c['key'])
                if stage:
                    out.setdefault((stage, node_key_of(c)), []).append(c)
        return out

    def node(self, stage, key):
        return self.state['nodes'].setdefault(f'{stage}|{key}', {'stage': stage, 'gate_key': key, 'state': 'OPEN', 'attempts': 0, 'no_improvement': 0,
                                                                 'signatures': [], 'plans': [], 'refusals': 0, 'first_seen': None, 'why': None})

    def stage_states(self, eid):
        failing = self.failing(eid)
        out = {}
        for st in self.state['stages']:
            mine = [k for k in failing if k[0] == st['id'] and self.node(*k)['state'] != 'SETTLED']
            if not mine:
                out[st['id']] = 'PASS'
            elif all(self.node(*k)['state'] in ('BLOCKED', 'ESCALATED') for k in mine):      # AMENDABLE still waits: it is OPEN
                out[st['id']] = 'BLOCKED'
            elif st['id'] == 'photo' and [k[1] for k in mine] == ['photo.looked'] and any(v != 'PASS' for v in out.values()):
                out[st['id']] = 'BLOCKED' if any(v == 'BLOCKED' for v in out.values()) else 'WAITS'    # not looked while an earlier stage fails
            else:
                out[st['id']] = 'OPEN'
        return out

    def clear_nodes(self, eid):
        """A node whose checks hold now is no longer anyone's to repair, whatever stopped it before (another repair
        removed its cause): it is closed as cleared, and said so."""
        failing = self.failing(eid)
        looked = self.looked(eid)
        for key, node in self.state['nodes'].items():
            if base_key(node['gate_key']).startswith(JUDGED) and not looked:
                continue                    # no look at this state: a judged failure is neither seen nor cleared
            if (node['stage'], node['gate_key']) not in failing and node['state'] in ('OPEN', 'AMENDABLE', 'BLOCKED', 'ESCALATED', 'SETTLED'):
                was = node['state']
                node.update({'state': 'FIXED', 'why': 'CLEARED', 'cleared_at_step': self.state['head']['step']})
                if was != 'OPEN' or node['attempts']:
                    self.record('cleared', {'node': key, 'was': was, 'by_step': self.state['head']['step'], 'note': 'its checks hold now: another repair removed the cause'},
                                stage=node['stage'], node=key, ids=self.state.get('ids'))

    def checkpoint_of(self, stage=None):
        """A checkpoint is references, no new store: the step's .blend and state, the specs, the gate states."""
        s = self.state
        head = s['head']
        return {'stage': stage, 'step': head['step'], 'blend': head['blend'], 'blend_sha256': head['sha256'], 'scene_snapshot': head['snapshot'],
                'state_file': head['state_file'], 'gate_spec': {'file': s['spec']['gate_spec_file'], 'sha256': s['spec']['gate_spec_sha256']},
                'scene_spec': {'file': s['spec']['scene_spec_file'], 'sha256': s['spec']['scene_spec_sha256']} if s['spec'].get('scene_spec_file') else None,
                'gates': {'eval': head.get('eval'), 'file': (s['evals'].get(head.get('eval') or '') or {}).get('file'),
                          'states': {g['gate']: g['pass'] for g in self.gate_rows(head['eval'])['gates']} if head.get('eval') else None},
                'run_state': str(self.root / 'run.json'), 'mission': s.get('mission')}

    def commit_stages(self, states):
        s = self.state
        for st in s['stages']:
            done = s['stage_commits'].get(st['id'])
            if states[st['id']] == 'PASS' and not done:         # once, at the step where the stage first held
                cp = self.checkpoint_of(st['id'])
                s['stage_commits'][st['id']] = {'step': s['head']['step'], 'snapshot': s['head']['snapshot'], 'at': now(), 'checkpoint': cp}
                self.record('checkpoint', cp, stage=st['id'], ids=s.get('ids'))

    # ---- DIAGNOSE ----------------------------------------------------------------------------------------------------------
    def lessons_file(self):
        return Path(self.cfg.get('lessons') or self.root / 'lessons.jsonl')

    def lessons(self):
        return fold_lessons(self.lessons_file())

    def provenance_of(self, key, uids, names):
        """The specification's doubt about what a check holds the scene against: [{source, confidence, …}]."""
        out = []
        by_name = {n: u for u, n in names.items()}
        for p in (self.spec() or {}).get('provenance') or []:
            ref = p.get('object')
            if p.get('key') == key and ref is None and p.get('scene_level'):
                out.append(dict(p))             # a clause about the whole scene (counts): it holds whatever objects fail it
                continue
            uid = ref if ref in names else by_name.get(ref)
            if p.get('key') == key and uid in uids:
                out.append({**p, 'uid': uid})
        return out

    def diagnose(self, eid, stage):
        """The Diagnoses of a stage's open nodes at an evaluation."""
        s = self.state
        res = self.eval_result(eid)
        names = res.get('names') or {}
        failing = self.failing(eid)
        everything = [c for cs in failing.values() for c in cs]
        graph = {row['uid']: row for row in ((res.get('graph') or {}).get('objects') or [])}
        lessons = self.lessons()
        out = []
        for (st, key), checks in sorted(failing.items()):
            node = self.node(st, key)
            if st != stage or node['state'] not in ('OPEN', 'AMENDABLE'):
                continue
            if key not in FIRST and key.startswith(JUDGED) and any(base_key(k) in FIRST and self.node(s_, k)['state'] in ('OPEN', 'AMENDABLE')
                                                                   for (s_, k) in failing if s_ == st):
                continue                    # a mirrored layout first: what else the reviewer saw is about the wrong side
            waits_for = GROUP_LAST.get(key)
            if waits_for and any(base_key(k) == waits_for and self.node(s_, k)['state'] in ('OPEN', 'AMENDABLE') for (s_, k) in failing if s_ == st):
                continue                    # what is missing is judged once each object's own look is settled
            node_key, key = key, base_key(key)
            sig = signature(st, key, checks)
            fid = f'F-{st}-{key.split(".", 1)[1]}-{sig[:8]}'
            uids = list(dict.fromkeys(u for c in checks for u in c['objects']))
            measured = [c for c in checks if c['pass'] is False and (c.get('measure') or {}).get('value') is not None and not c['key'].startswith(JUDGED)]
            evidence = [{'id': f'e{i + 1}', 'kind': 'measured' if c in measured else 'judged' if c['key'].startswith(JUDGED) and c['pass'] is False else 'unmeasured', 'check': c['key'],
                         'say': c['say'], 'measure': c['measure'],
                         'objects': c['objects'], 'detail': c['evidence'][:3]} for i, c in enumerate(checks[:8])]
            own = unique_ops(op for c in checks for op in (c['repair'] if isinstance(c['repair'], list) else [c['repair']] if c['repair'] else []))
            related = []
            for c in everything:
                if c['key'] != key and set(c['objects']) & set(uids):
                    related.append({'gate_key': c['key'], 'stage': self.stage_of_key(c['key']), 'say': c['say'], 'objects': c['objects'],
                                    **({'repair': c['repair']} if c['repair'] else {})})
            rule, klass, text = CAUSES.get(key, ('unknown', 'operation', 'the cause is not known from the measure alone'))
            # the root, not its consequences: an object that fails because the parent it hangs on fails the same check
            # is not a second error, and repairing each child would move it twice
            parents = res.get('parents') or {}
            primaries = {c['uid'] for c in checks if c['uid']}

            def under(u):
                seen = set()
                while parents.get(u) and u not in seen:
                    seen.add(u)
                    u = parents[u]
                    if u in primaries:
                        return u
                return None
            followers = {u: under(u) for u in primaries if under(u)}
            if followers:
                roots = sorted({names.get(r, r) for r in followers.values()})
                own = unique_ops(op for c in checks if c['uid'] not in followers
                                 for op in (c['repair'] if isinstance(c['repair'], list) else [c['repair']] if c['repair'] else []))
                text += f'; {len(followers)} of the failing objects hang on {", ".join(roots)}, which fails the same check: they follow it (repair the parent, not each child)'
                rule = 'parent_' + rule
            confidence = 0.8 if (own and measured) else 0.6 if measured else 0.3
            alternatives = []
            if key == 'camera.in_frame' and any(r['gate_key'] in ('camera.lens', 'geometry.constraint_conflict', 'camera.aim') for r in related):
                rule, text, confidence = 'cascade', 'follows from another failure on the same camera (its lens, a constraint or its aim): repair that first', 0.5
            if key in ('camera.aim',) and any(r['gate_key'] == 'geometry.constraint_conflict' for r in related):
                rule, text, confidence = 'cascade', 'follows from a constraint conflict on the same camera', 0.5
            doubt = self.provenance_of(key, uids, names)
            if doubt:
                least = min(d['confidence'] for d in doubt)
                confidence = round(min(confidence, 0.5, max(least, 0.05)), 3)
                alternatives.append(f'the specification itself may be wrong here: it comes from {doubt[0]["source"]} with confidence {least:g}' +
                                    (f' (to verify: {doubt[0]["to_verify_by"]})' if doubt[0].get('to_verify_by') else ''))
            # keys asked for on an object a Follow Path constraint moves (2026-11-12, testb-4: GLM keyed the camera's
            # location on top of its path twice; each time the path's offset displaced it and the repair was rolled back)
            on_path = [u for u in uids if any(str(c.get('type')) == 'FOLLOW_PATH' for c in (graph.get(u) or {}).get('constraints') or [])]
            if on_path and key in ('animation.keyframes', 'object.position', 'animation.moving'):
                who = ', '.join(names.get(u, u) for u in on_path)
                rule, klass = 'keys_over_path', 'understanding'
                text = (f'{who} moves by a Follow Path constraint: keys on top of a path constraint displace the object (the path adds its own position to the '
                        'keyed location), so keying the location that is asked for moves it off its path. Either the keys are not needed for this motion (then the '
                        'clause that asks for them is wrong: correct it with op "amend" if it is not the brief\'s) or the path must go and the motion be keyed')
                own = [op for op in own if op.get('op') != 'keyframe']
            if not measured:
                confidence = min(confidence, 0.5)           # no measured evidence: never more than a guess
            suggestion = {'ops': own, 'from': 'gate'} if own else None
            if suggestion is None:
                # the same error seen by two gates (a material without its image is an external file that is missing): the
                # other gate's repair is this one's. Other related failures keep their own repairs under `related`; they are
                # not merged into a suggestion for this failure.
                twin = SAME_ERROR.get(key)
                borrowed = unique_ops(op for r in related if r.get('repair') and r['gate_key'] == twin for op in (r['repair'] if isinstance(r['repair'], list) else [r['repair']]))
                if borrowed:
                    suggestion = {'ops': borrowed, 'from': f'related: {twin}'}
            history = [{'lesson': l['lesson_id'], 'fix': l['fix'], 'trust': l['trust'], 'verified_repairs': len(l['evidence']), 'scenes': len(l['scenes'])}
                       for l in lessons.values() if l['pattern']['gate_key'] == key][:4]
            if suggestion is None and history:
                trusted = [h for h in history if h['trust'] == 'verified']
                if trusted:
                    suggestion = {'ops': None, 'from': f'lesson {trusted[0]["lesson"]}', 'note': trusted[0]['fix']}
            worst = max(checks, key=badness)
            left = s['bounds']['attempts'] - node['attempts']
            d = {'failure_id': fid, 'stage': st, 'gate': checks[0]['gate'], 'gate_key': node_key, 'signature': sig,
                 **({'check': key, 'only': {'uid': uids[0], 'name': names.get(uids[0]),
                                            'note': 'one object\'s failure: its repair may touch only this object and its children'}} if node_key != key else {}),
                 **({'judged': {'by': 'a fresh model looking at the render beside the photo (scene_look.py rubric ' + __import__('scene_look').RUBRIC_VERSION + ')',
                                'note': 'a judgement, not a measurement: the verification looks again with a fresh model, and Blender\'s measured gates must all '
                                        'still hold'}} if key.startswith(JUDGED) else {}),
                 'objects': [{'uid': u, 'name': names.get(u), **({'follows': followers[u]} if u in followers else {})} for u in uids],
                 'metric': worst['measure'], 'failing_checks': len(checks),
                 'evidence': evidence,
                 'suspected_cause': {'rule': rule, 'class': klass, 'text': text, 'alternatives': alternatives},
                 'confidence': confidence, 'measured': bool(measured),
                 'suggestion': suggestion, 'related': related[:6],
                 'may_affect': MAY_AFFECT.get(st, []),
                 'history': history, 'provenance': doubt,
                 'graph': [compact_row(graph[u]) for u in uids[:4] if u in graph],
                 'attempts': {'used': node['attempts'], 'left': 0 if node['state'] == 'AMENDABLE' else left, 'without_improvement': node['no_improvement']},
                 **({'amendable': {'clause': [{k: p.get(k) for k in ('id', 'key', 'source', 'confidence')} for p in doubt][:3],
                                   'how': 'op "amend" {failure_id, spec: absolute path of the corrected Scene Specification, reason, evidence: [ids]}: only clauses '
                                          'whose source is not "user", and only how they are met; the brief\'s part must stay as it is',
                                   **({'state': 'AMENDABLE', 'only': ['amend', 'escalate']} if node['state'] == 'AMENDABLE' else {})}}
                    if doubt and s['spec'].get('scene_spec_file') else {}),
                 'scene': {'step': s['head']['step'], 'snapshot': s['head']['snapshot']}}
            if node['first_seen'] is None:
                node['first_seen'] = self.clock()           # the node's time budget runs from its first Diagnosis
            if node.get('failure_id') != fid:
                node['failure_id'] = fid
                self.record('diagnosis', d, stage=st, node=f'{st}|{node_key}', uids=uids, ids=s.get('ids'))
            out.append(d)
        return out

    # ---- REFLECT: what a submission must be ----------------------------------------------------------------------------
    def resolve(self, ref, names):
        """A uid for a name, a uid, a unique prefix of 8+, or {uid | name}; None when it names nothing in the scene."""
        if isinstance(ref, dict):
            return self.resolve(ref.get('uid') or ref.get('name'), names)
        if not isinstance(ref, str):
            return None
        if ref in names:
            return ref
        hits = [u for u, n in names.items() if n == ref]
        if len(hits) == 1:
            return hits[0]
        if len(ref) >= 8 and all(c in '0123456789abcdef' for c in ref):
            hits = [u for u in names if u.startswith(ref)]
            if len(hits) == 1:
                return hits[0]
        return None

    def check_reflection(self, diagnosis, reflection, names):
        """(problems, the reflection as kept). A reflection is fields, each answering one of the eight questions."""
        problems = []
        if self.off('reflection'):
            r = reflection if isinstance(reflection, dict) else {}
            touch = []
            for ref in r.get('touch') if isinstance(r.get('touch'), list) else []:
                uid = SCENE if ref == SCENE else self.resolve(ref, names)
                if uid:
                    touch.append(uid)
            touch = touch or [o['uid'] for o in diagnosis.get('objects') or [] if o.get('uid')] or [SCENE]
            return [], {'failure_id': diagnosis['failure_id'], 'stage': diagnosis['stage'], 'error_class': diagnosis['suspected_cause']['class'], 'evidence': [],
                        'alternatives': '', 'history': '', 'local': True, 'may_break': [], 'next_check': [base_key(diagnosis['gate_key'])],
                        'touch': list(dict.fromkeys(touch)), 'cause': str(r.get('cause') or '')[:1200],
                        'confidence': {'stated': diagnosis['confidence'], 'effective': min(diagnosis['confidence'], 0.5), 'cap': 0.5, 'why': 'reflection switched off'}}
        if not isinstance(reflection, dict):
            return ['reflection must be an object with the fields ' + ', '.join(REFLECTION_FIELDS)], None
        for k in REFLECTION_FIELDS:
            if reflection.get(k) in (None, '', []) and k not in ('may_break', 'touch', 'local'):
                problems.append(f'reflection.{k} is missing')
        for k in ('may_break', 'touch', 'local'):
            if k not in reflection:
                problems.append(f'reflection.{k} is missing' + (' (an empty list says: nothing)' if k != 'local' else ' (true or false)'))
        stages = [st['id'] for st in self.state['stages']]
        if reflection.get('stage') and reflection['stage'] not in stages:
            problems.append(f'reflection.stage must be one of {stages}')
        if reflection.get('error_class') and reflection['error_class'] not in ERROR_CLASSES:
            problems.append(f'reflection.error_class must be one of {list(ERROR_CLASSES)}')
        known = {e['id']: e for e in diagnosis['evidence']}
        cited = reflection.get('evidence') if isinstance(reflection.get('evidence'), list) else [reflection.get('evidence')] if reflection.get('evidence') else []
        cited = [str(c) for c in cited]
        unknown = [c for c in cited if c not in known]
        if cited and unknown:
            problems.append(f'reflection.evidence cites {unknown}: the Diagnosis has {sorted(known)}')
        if 'local' in reflection and not isinstance(reflection['local'], bool):
            problems.append('reflection.local must be true or false')
        nxt = reflection.get('next_check') if isinstance(reflection.get('next_check'), list) else [reflection.get('next_check')] if reflection.get('next_check') else []
        if nxt and diagnosis['gate_key'] not in nxt and base_key(diagnosis['gate_key']) not in nxt:
            problems.append(f'reflection.next_check must include the failing key {base_key(diagnosis["gate_key"])!r}')
        touch, bad = [], []
        for ref in reflection.get('touch') if isinstance(reflection.get('touch'), list) else []:
            if ref == SCENE:
                touch.append(SCENE)
                continue
            uid = self.resolve(ref, names)
            (touch if uid else bad).append(uid or ref)
        if bad:
            problems.append(f'reflection.touch names what is not in the scene: {bad}')
        if len(touch) > self.state['bounds']['touch_max']:
            problems.append(f'reflection.touch names {len(touch)} things: a local repair touches at most {self.state["bounds"]["touch_max"]}')
        only = (diagnosis.get('only') or {}).get('uid')
        if only:
            # one object's failure: its repair is that object's (and what hangs on it), nothing else, not the scene
            res = self.eval_result(self.state['head']['eval']) if (self.state.get('head') or {}).get('eval') else {}
            family = self.allowed([only], res)
            beyond = [t for t in touch if t == SCENE or t not in family]
            if beyond:
                problems.append(f'{diagnosis["failure_id"]} is {names.get(only, only)}\'s alone: touch may name only it and its children, not '
                                f'{", ".join(names.get(t, t) for t in beyond)} (each other object\'s look against the photo is its own failure)')
        if problems:
            return problems, None
        try:
            stated = float(reflection.get('confidence', diagnosis['confidence']))
        except (TypeError, ValueError):
            stated = diagnosis['confidence']
        measured = [c for c in cited if known[c]['kind'] == 'measured']
        agrees = reflection['stage'] == diagnosis['stage'] and reflection['error_class'] == diagnosis['suspected_cause']['class']
        # a judgement the measures do not carry stays a guess: at most 0.5 without measured evidence, or where it departs from them
        cap = 1.0 if (measured and agrees) else 0.5
        kept = {'failure_id': diagnosis['failure_id'], 'stage': reflection['stage'], 'error_class': reflection['error_class'], 'evidence': cited,
                'alternatives': str(reflection['alternatives'])[:1200], 'history': str(reflection['history'])[:600], 'local': reflection['local'],
                'may_break': [str(x)[:200] for x in (reflection['may_break'] if isinstance(reflection['may_break'], list) else [reflection['may_break']])][:12],
                'next_check': [str(x)[:120] for x in nxt][:12], 'touch': list(dict.fromkeys(touch)), 'cause': str(reflection.get('cause') or '')[:1200],
                'confidence': {'stated': stated, 'effective': round(min(max(stated, 0.0), cap), 3), 'cap': cap,
                               'why': 'measured evidence cited and consistent with the Diagnosis' if cap == 1.0 else
                                      'no measured evidence cited' if not measured else 'departs from what the measures say (stage or class)'}}
        return [], kept

    def subjects(self, op, names):
        """(uids an op changes, scene-level?, unresolved refs)."""
        name = op.get('op')
        refs, scene_level = [], False
        if name == 'set':
            target = op.get('target')
            if op.get('datablock') is not None or target in ('scene', 'render', 'world'):
                scene_level = True
            else:
                refs.append(target if target is not None else op.get('uid'))
        elif name == 'parent':
            refs.append(op.get('child') if op.get('child') is not None else op.get('child_uid') if op.get('child_uid') is not None else op.get('uid'))
        elif name in ('delete', 'select', 'join'):
            refs += list(op.get('targets') or []) + ([op['target']] if op.get('target') is not None else []) + ([op['uid']] if op.get('uid') is not None else [])
        elif name == 'collection':
            refs += list(op.get('objects') or [])
        elif name in ('create', 'proxy_character'):
            pass
        elif name == 'camera' and op.get('name') and op.get('uid') is None and op.get('target') is None:
            pass                                                # makes a camera
        elif name == 'mirror_layout':
            scene_level = True                                  # the whole layout: touch names "scene"
        else:
            ref = op.get('uid') if op.get('uid') is not None else op.get('target')
            if ref is None and name == 'camera':
                scene_level = False
                ref = '__scene_camera__'
            refs.append(ref)
        uids, bad = [], []
        for r in refs:
            if r == '__scene_camera__':
                uids.append(r)
                continue
            u = self.resolve(r, names)
            (uids if u else bad).append(u or r)
        return uids, scene_level, bad

    def check_plan(self, diagnosis, node, plan, touch, names, camera_uid):
        problems = []
        if not isinstance(plan, dict):
            return ['plan must be an object: {ops: [typed operations]}'], None
        ops = plan.get('ops')
        code = plan.get('code')
        if not ops and not code:
            return ['plan.ops is empty: give the typed operations of the repair'], None
        if ops is not None and (not isinstance(ops, list) or not all(isinstance(o, dict) for o in ops)):
            return ['plan.ops must be a list of operations, each an object with `op`'], None
        ops = ops or []
        if len(ops) > self.state['bounds']['ops_max']:
            problems.append(f'plan.ops has {len(ops)} operations: a minimal repair has at most {self.state["bounds"]["ops_max"]}')
        if code:
            has_typed = bool((diagnosis.get('suggestion') or {}).get('ops'))
            if has_typed and node['attempts'] == 0:
                problems.append('plan.code is refused here: a typed operation repairs this failure (see suggestion); code is for what no operation can express')
            if not str(plan.get('justification') or '').strip():
                problems.append('plan.code needs plan.justification: why no typed operation can do it')
        for i, op in enumerate(ops):
            name = op.get('op')
            if name not in OPS:
                problems.append(f'plan.ops[{i}].op {name!r} is not an operation: {", ".join(OPS)}')
                continue
            if name in MAKES and base_key(diagnosis['gate_key']) not in MAY_MAKE:
                problems.append(f'plan.ops[{i}] ({name}) makes new objects: a repair of {diagnosis["gate_key"]} changes what is there')
            uids, scene_level, bad = self.subjects(op, names)
            if bad:
                problems.append(f'plan.ops[{i}] ({name}) names what is not in the scene: {bad}')
            if scene_level and SCENE not in touch and not touch:
                problems.append(f'plan.ops[{i}] ({name}) changes a setting of the scene: put "scene" (or the objects that use it) in reflection.touch')
            if name == 'mirror_layout' and (SCENE not in touch or len(ops) != 1):
                problems.append('mirror_layout is the whole layout in one operation: it is the plan\'s only operation, and reflection.touch names "scene"')
            for u in uids:
                u = camera_uid if u == '__scene_camera__' else u
                if u and u not in touch:
                    problems.append(f'plan.ops[{i}] ({name}) changes {names.get(u, u)} ({u}), which reflection.touch does not name')
        if problems:
            return problems, None
        kept = {'ops': ops, **({'code': str(code), 'justification': str(plan.get('justification'))[:600]} if code else {})}
        kept['sha256'] = sha256_text(canonical({k: kept[k] for k in ('ops', 'code') if k in kept}))
        return [], kept

    # ---- the inbox ------------------------------------------------------------------------------------------------------
    def next_submission(self):
        answered = self.state['seq']['answered']
        waiting = sorted(int(p.stem) for p in (self.root / 'inbox').glob('[0-9]*.json') if int(p.stem) > answered)
        if not waiting:
            return None
        sub = read_json(self.root / 'inbox' / f'{waiting[0]:06d}.json')
        return {**(sub or {'op': 'invalid'}), 'seq': waiting[0]}

    def answer(self, seq, body):
        s = self.state
        s['seq']['answered'] = max(s['seq']['answered'], seq)
        write_whole(self.root / 'answers' / f'{seq:06d}.json', {'seq': seq, 'at': now(), **body})

    # ---- REPAIR / VERIFY / COMMIT ----------------------------------------------------------------------------------------
    def watch_outside(self):
        """OUTSIDE_EDIT: a file the run owns (its given scene, its output, a package it exported) that is not what the
        loop read or wrote. Recorded once per file and content, with both hashes; it is never read back and never counted."""
        s = self.state
        seen = {(e['path'], e['found_sha256']) for e in s.setdefault('outside_edits', [])}
        new = [f for f in outside_findings(s) if (f['path'], f['found_sha256']) not in seen]
        for f in new:
            f.update({'at_step': (s.get('head') or {}).get('step'), 'at': now()})
            s['outside_edits'].append(f)
            self.record('outside_edit', f, ids=s.get('ids'))
        if new:
            self.save()
        return new

    def amendable(self, node):
        """Can this node's failure be settled by correcting the specification without a person? Only when its failing
        check comes from a clause the writer did not take from the brief (source not "user"), and amendments are left."""
        s = self.state
        if not s['spec'].get('scene_spec_file') or len(s.get('amendments') or []) >= s['bounds']['amendments'] or not (s.get('head') or {}).get('eval'):
            return []
        checks = self.failing(s['head']['eval']).get((node['stage'], node['gate_key'])) or []
        return self.provenance_of(base_key(node['gate_key']), [u for c in checks for u in c['objects']], self.eval_result(s['head']['eval']).get('names') or {})

    def block(self, node, why, detail=None, ids=None):
        if node['state'] in ('BLOCKED', 'ESCALATED'):
            return
        if node['state'] == 'OPEN' and why in SETTLE_ON and base_key(node['gate_key']) in SETTLEABLE and self.cfg.get('look') and not self.off('second_opinion'):
            # round 10: a judged finding that repairs could not move is asked again before it stops the run: fresh
            # close-up looks settle it as the reviewer's noise, or confirm it (then it is a person's, with that evidence)
            verdict, second = self.second_opinion(node)
            if verdict == 'noise':
                node.update({'state': 'SETTLED', 'why': 'SETTLED_NOISE', 'settled_at_step': (self.state.get('head') or {}).get('step'),
                             'settles': node.get('settles', 0) + 1, 'settled_after': why})
                self.record('settled', {'why': why, 'failure_id': node.get('failure_id'), 'second_opinion': second, 'attempts': node['attempts'],
                                        'note': 'fresh close-up looks do not see the finding again: it is settled as the reviewer\'s noise and does not '
                                                'stop the run; it opens again if a later repair changes this object'},
                            stage=node['stage'], node=f'{node["stage"]}|{node["gate_key"]}', ids=ids or self.state.get('ids'))
                return
            if verdict == 'confirmed':
                detail = {**(detail or {}), 'confirmed_by': second,
                          'reason': 'fresh close-up looks see the same defect again: a real one the loop could not repair, for a person'}
                why = 'CONFIRMED_' + why
        if node['state'] == 'OPEN' and why in ('REPEATED_SIGNATURE', 'NO_IMPROVEMENT', 'ATTEMPTS_EXHAUSTED') and not self.off('amend') and self.amendable(node):
            # repairs of the scene are spent, and what fails is held against the writer's own estimate: the run waits
            # for the one thing left that is not a person's, an amendment of that clause (or an escalation)
            node.update({'state': 'AMENDABLE', 'why': why, 'amendable_since': now()})
            self.record('amendable', {'why': why, 'detail': detail, 'attempts': node['attempts'], 'failure_id': node.get('failure_id'),
                                      'provenance': self.amendable(node)[:4],
                                      'note': 'no repair attempt is left; op "amend" may correct the clause this check comes from, or op "escalate" leaves it to a person'},
                        stage=node['stage'], node=f'{node["stage"]}|{node["gate_key"]}', ids=ids or self.state.get('ids'))
            return
        node['state'] = 'ESCALATED' if why == 'ESCALATED' else 'BLOCKED'
        node['why'] = why
        node['blocked_at'] = now()
        s = self.state
        failing = self.failing(s['head']['eval']).get((node['stage'], node['gate_key'])) or []
        self.record('blocked', {'why': why, 'detail': detail, 'attempts': node['attempts'], 'without_improvement': node['no_improvement'],
                                'signatures': node['signatures'], 'failure_id': node.get('failure_id'),
                                'evidence': [{'key': c['key'], 'objects': c['objects'], 'measure': c['measure'], 'say': c['say']} for c in failing][:8],
                                'for': 'a person'},
                    stage=node['stage'], node=f'{node["stage"]}|{node["gate_key"]}', uids=[u for c in failing for u in c['objects']], ids=ids or s.get('ids'))

    def handle(self, sub):
        """One submission: refused with reasons, or an attempt run to its commit or rollback. Returns the answer."""
        s = self.state
        ids = sub.get('ids') or {}
        seq = sub['seq']
        pending = {d['failure_id']: d for d in (s.get('diagnoses') or {}).values()}
        d = pending.get(sub.get('failure_id'))
        if sub.get('op') not in ('repair', 'escalate', 'amend') or d is None:
            body = {'accepted': False, 'code': 'STALE_FAILURE' if sub.get('op') in ('repair', 'escalate', 'amend') else 'NOT_BUILDING' if sub.get('op') in ('build', 'built') else 'INVALID_INPUT',
                    'problems': [f'{sub.get("failure_id")!r} is not an open failure of this scene now: {sorted(pending)}'] if sub.get('op') in ('repair', 'escalate', 'amend')
                    else ['the scene is not being built (any more): what is wrong with it comes back as failures, each repaired with op "repair"'] if sub.get('op') in ('build', 'built')
                    else [f'unknown op {sub.get("op")!r}']}
            self.answer(seq, body)
            self.save()
            return body
        node = self.node(d['stage'], d['gate_key'])
        if sub['op'] == 'amend':
            if self.off('amend'):
                body = {'accepted': False, 'code': 'REFUSED', 'problems': ['amendments are switched off in this run: repair the scene or escalate'], 'failure_id': d['failure_id']}
                self.answer(seq, body)
                self.save()
                return body
            return self.handle_amend(sub, d, node, ids, seq)
        res = self.eval_result(s['head']['eval'])
        names = res.get('names') or {}
        problems, reflection = self.check_reflection(d, sub.get('reflection'), names)
        if node['state'] == 'AMENDABLE' and sub['op'] == 'repair':
            problems = [f'no repair attempt is left for {d["failure_id"]} ({node["why"]}). The check comes from a clause of the specification that is not the '
                        'brief\'s (its source is not "user"): correct that clause with op "amend" {failure_id, spec, reason, evidence}, or leave it to a person with op "escalate"'] + problems
        plan = None
        if not problems and sub['op'] == 'repair':
            problems, plan = self.check_plan(d, node, sub.get('plan'), reflection['touch'], names, (res.get('graph') or {}).get('camera_uid'))
            if not problems and plan['sha256'] in [p['sha256'] for p in node['plans'] if p['verdict'] != 'COMMITTED']:
                problems = ['this exact plan was tried on this failure and did not hold: a repeated strategy is not an attempt at a repair']
        mirror = None
        if not problems and sub['op'] == 'repair' and any(o.get('op') == 'mirror_layout' for o in plan['ops']):
            mirror, why = self.mirror_spec(res)
            if why:
                problems = [why]
        if not problems and sub['op'] == 'escalate' and reflection['error_class'] == 'operation' and not str(sub.get('reason') or '').strip():
            problems = ['escalate needs a reason (why this cannot or must not be repaired here)']
        if problems:
            node['refusals'] += 1
            body = {'accepted': False, 'code': 'REFUSED', 'problems': problems[:12], 'failure_id': d['failure_id'],
                    'refusals': {'used': node['refusals'], 'left': s['bounds']['refusals'] - node['refusals']}}
            self.record('refused', {'failure_id': d['failure_id'], 'problems': problems[:12], 'submission': seq}, stage=d['stage'], node=f'{d["stage"]}|{d["gate_key"]}', ids=ids)
            if node['refusals'] >= s['bounds']['refusals']:
                self.block(node, 'REFUSALS_EXHAUSTED', {'refusals': node['refusals']}, ids)
                body['node'] = {'state': node['state'], 'why': node['why']}
            self.answer(seq, body)
            self.save()
            return body
        uids = [o['uid'] for o in d['objects']]
        rseq = self.record('reflection', reflection, stage=d['stage'], node=f'{d["stage"]}|{d["gate_key"]}', uids=uids + [u for u in reflection['touch'] if u != SCENE], ids=ids)
        if sub['op'] == 'escalate':
            self.block(node, 'ESCALATED', {'reason': str(sub.get('reason') or '')[:1200], 'reflection': rseq, 'error_class': reflection['error_class']}, ids)
            body = {'accepted': True, 'verdict': 'ESCALATED', 'failure_id': d['failure_id'], 'node': {'state': node['state'], 'why': node['why']}}
            self.answer(seq, body)
            self.save()
            return body
        s['seq']['attempt'] += 1
        aid = f'A{s["seq"]["attempt"]:03d}'
        s['in_flight'] = {'attempt': aid, 'node': f'{d["stage"]}|{d["gate_key"]}', 'stage': d['stage'], 'gate_key': d['gate_key'], 'failure_id': d['failure_id'],
                          'submission': seq, 'plan': plan, 'reflection': reflection, 'reflection_record': rseq, 'from_step': s['head']['step'],
                          'from_snapshot': s['head']['snapshot'], 'before_eval': s['head']['eval'], 'before_signature': d['signature'],
                          'phase': 'APPLYING', 'resumes': 0, 'started': now(), 'ids': ids, 'uids': uids,
                          'suggested': bool((d.get('suggestion') or {}).get('ops')),
                          'suggestion_ops': (d.get('suggestion') or {}).get('ops'), 'evidence_frames': evidence_frames(d),
                          **({'spec_after': mirror} if mirror else {})}
        self.record('repair', {'failure_id': d['failure_id'], 'plan': plan, 'touch': reflection['touch'], 'from_step': s['head']['step'], 'reflection': rseq},
                    stage=d['stage'], node=s['in_flight']['node'], attempt=aid, uids=uids + [u for u in reflection['touch'] if u != SCENE], ids=ids)
        self.save()                         # the attempt is on disk before anything is applied
        return self.run_attempt()

    # ---- BUILD: a scene made from nothing, edit by edit, each a step ------------------------------------------------------
    def handle_build(self, sub):
        """One submission while the scene is being built: a build edit (typed operations, applied as one transaction to a
        copy of the head step and kept as the next step when Blender accepted it), or `built`."""
        s = self.state
        seq, ids = sub['seq'], sub.get('ids') or {}
        if sub.get('op') == 'built':
            s['phase'] = 'REPAIR'
            names = self.eval_result(s['head']['eval']).get('names') if s['head'].get('eval') else None
            s['scene']['identity'] = scene_identity(names) if names else None
            self.record('built', {'by': 'caller', 'edits': s['build']['edits'], 'step': s['head']['step']}, ids=ids)
            body = {'accepted': True, 'verdict': 'BUILT', 'edits': s['build']['edits'], 'note': 'the scene is measured stage by stage now; what fails comes back as failures to repair'}
            self.answer(seq, body)
            self.save()
            return body
        problems = []
        ops, code = sub.get('ops'), sub.get('code')
        if sub.get('op') != 'build':
            problems.append('the scene is being built: send op "build" {ops, intent}, and op "built" when it is all there; failures are repaired after that')
        elif not ops and not code:
            problems.append('build needs ops: a list of typed operations')
        elif ops is not None and (not isinstance(ops, list) or not all(isinstance(o, dict) for o in ops)):
            problems.append('ops must be a list of operations, each an object with `op`')
        else:
            if len(ops or []) > s['bounds']['build_ops']:
                problems.append(f'{len(ops)} operations in one edit: at most {s["bounds"]["build_ops"]} (build in several edits)')
            problems += [f'ops[{i}].op {o.get("op")!r} is not an operation: {", ".join(OPS)}' for i, o in enumerate(ops or []) if o.get('op') not in OPS]
            if code and not str(sub.get('justification') or '').strip():
                problems.append('code needs justification: why no typed operation can do it')
        if problems:
            s['build']['refusals'] += 1
            body = {'accepted': False, 'code': 'REFUSED', 'problems': problems[:12]}
            self.record('refused', {'problems': problems[:12], 'submission': seq, 'phase': 'BUILD'}, stage='build', ids=ids)
            self.answer(seq, body)
            self.save()
            return body
        s['build']['edits'] += 1
        s['in_flight'] = {'kind': 'build', 'attempt': f'B{s["build"]["edits"]:03d}', 'submission': seq, 'from_step': s['head']['step'], 'from_snapshot': s['head']['snapshot'],
                          'plan': {'ops': ops or [], **({'code': str(code), 'justification': str(sub.get('justification'))[:600]} if code else {})},
                          'intent': str(sub.get('intent') or 'build')[:300], 'phase': 'APPLYING', 'resumes': 0, 'started': now(), 'ids': ids,
                          'stage': 'build', 'node': 'build', 'uids': []}
        self.save()
        return self.run_build()

    def run_build(self):
        s = self.state
        f = s['in_flight']
        b = s['bounds']
        bid, head = f['attempt'], s['head']
        out, state_out = self.work / f'attempt-{bid}.blend', self.work / f'attempt-{bid}.state.json'
        for p in (out, state_out, Path(str(out) + '.partial.blend')):
            p.unlink(missing_ok=True)
        request = {'op': 'apply', 'blend': head['blend'], 'out': str(out), 'ops': f['plan'].get('ops') or None, 'code': f['plan'].get('code'),
                   'justification': f['plan'].get('justification'), 'intent': f['intent'], 'subgoal': 'build', 'operation_id': f'{s["run"]}-{bid}-r{f["resumes"]}',
                   'session': f['ids'].get('session_id') or s['run'], 'trace': {k: f['ids'][k] for k in ('trace_id', 'span_id') if f['ids'].get(k)}}
        applied = problem = None
        for n in range(b['infra_retries'] + 1):
            applied, problem = self.backend.call(request, b['apply_s'], f'build-{bid}-r{f["resumes"]}-{n}')
            if problem is None or problem['code'] not in ('BLENDER_LOST', 'TIMEOUT'):
                break
            self.record('fault', {'during': 'build', 'try': n, **problem}, stage='build', attempt=bid, ids=f['ids'])
        body = {'accepted': True, 'edit': bid}
        after = None
        if problem:
            body.update({'verdict': 'NOT_BUILT', 'reason': problem['code'], 'error': problem})
        elif not applied.get('applied'):
            edit = applied.get('edit') or {}
            refuted = edit.get('refuted') or []
            body.update({'verdict': 'NOT_BUILT', 'reason': 'NOT_APPLIED', 'nothing_changed': True,
                         'error': edit.get('error') or {'code': 'VERIFY_REFUTED', 'message': 'the operations ran, but their own checks do not hold, so the edit was reverted: ' +
                                                        '; '.join(f'{r.get("kind")} of {r.get("object")}: {json.dumps(r.get("actual"), default=str)[:160]}' for r in refuted[:3])}})
        else:
            after, problem = self.evaluate(out, None, diff_from=head['state_file'], state_out=str(state_out), tag=f'build-verify-{bid}-r{f["resumes"]}')
            if problem:
                after, problem = self.evaluate(out, None, diff_from=head['state_file'], state_out=str(state_out), tag=f'build-verify-{bid}-r{f["resumes"]}-again')
            res = self.eval_result(after['id']) if after else {}
            told, fresh = applied.get('diff') or {}, res.get('diff') or {}
            differing = sorted(k for k in (set(told) | set(fresh)) - {'link'} if told.get(k) != fresh.get(k))
            if problem or applied.get('snapshot_sha256') != res.get('snapshot_sha256') or differing:
                body.update({'verdict': 'NOT_BUILT', 'reason': 'VERIFY_' + problem['code'] if problem else 'DIFF_INCONSISTENT',
                             'error': problem or {'code': 'DIFF_INCONSISTENT', 'fields': differing}})
                after = None
            else:
                revised = self.revised_keys(self.eval_result(head['eval']) if head.get('eval') in s['evals'] else {}, res)
                if revised:
                    # Building adds; it does not correct. Keys an earlier edit set, changed or removed now, are a
                    # correction made outside the loop's verification and rollback: refused, and nothing is kept.
                    body.update({'verdict': 'NOT_BUILT', 'reason': 'REVISION', 'nothing_changed': True,
                                 'error': {'code': 'REVISION', 'keys': revised[:12],
                                           'message': 'this edit changes or removes animation keys an earlier build edit set (' +
                                                      '; '.join(f'{r["object"]} {r["channel"]} at {", ".join(f"{x:g}" for x in r["frames"][:6])}' for r in revised[:4]) +
                                                      '). Correcting what is built is a repair: send op "built"; the loop measures the scene, and what fails comes back '
                                                      'as a failure to repair, verified and rolled back if it gets worse.'}})
                    after = None
        if after is not None:
            n = head['step'] + 1
            blend, state_file = self.work / f'step-{n:04d}.blend', self.work / f'step-{n:04d}.state.json'
            os.replace(out, blend)
            os.replace(state_out, state_file)
            step = {'step': n, 'blend': str(blend), 'sha256': applied['out_sha256'], 'snapshot': after['snapshot'], 'state_file': str(state_file),
                    'from_step': f['from_step'], 'attempt': bid, 'kind': 'build', 'committed': now()}
            s['steps'].append(step)
            s['head'] = {**{k: step[k] for k in ('step', 'blend', 'sha256', 'snapshot', 'state_file')}, 'eval': after['id']}
            s['evals'][after['id']]['step'] = n
            s['lineage'].append(after['snapshot'])
            res = self.eval_result(after['id'])
            names = res.get('names') or {}
            made = [{'uid': u, 'name': names.get(u)} for u in (res.get('diff') or {}).get('added') or []]
            edit = applied.get('edit') or {}
            body.update({'verdict': 'BUILT', 'step': n, 'made': made[:60], 'changed': [names.get(u, u) for u in (res.get('diff') or {}).get('touched') or [] if u not in {m['uid'] for m in made}][:40],
                         'results': edit.get('results'), 'notes': edit.get('notes'), 'audit': edit.get('audit'), 'pending_in_blender': edit.get('kept'),
                         'objects_now': len(names),
                         'measured': 'not while building: the stages are measured when you send op "built", and what fails then is repaired through the loop'})
            self.record('build', {'edit': bid, 'intent': f['intent'], 'plan': f['plan'], 'step': step, 'made': made, 'diff': {k: (res.get('diff') or {}).get(k) for k in ('touched', 'added', 'removed')},
                                  'gates': self.gate_rows(after['id']), 'checkpoint': self.checkpoint_of('build')}, stage='build', attempt=bid,
                        uids=[m['uid'] for m in made] + list((res.get('diff') or {}).get('touched') or []), ids=f['ids'])
        else:
            for p in (out, state_out):
                p.unlink(missing_ok=True)
            self.record('build', {'edit': bid, 'intent': f['intent'], 'plan': f['plan'], 'verdict': body['verdict'], 'reason': body.get('reason'), 'error': body.get('error'),
                                  'head_file_intact': sha256_file(s['head']['blend']) == s['head']['sha256']}, stage='build', attempt=bid, ids=f['ids'])
        s['in_flight'] = None
        self.answer(f['submission'], body)
        self.save()
        return body

    @staticmethod
    def revised_keys(before_res, after_res):
        """Keys that existed before an edit and are changed or gone after it: [{uid, object, channel, frames}]."""
        kb, ka = before_res.get('keys') or {}, after_res.get('keys') or {}
        names = after_res.get('names') or before_res.get('names') or {}
        out = []
        for u, chans in kb.items():
            for ch, pts in chans.items():
                now_ = {round(fr, 3): v for fr, v in (ka.get(u) or {}).get(ch) or []}
                frames = [fr for fr, v in pts if round(fr, 3) not in now_ or abs(now_[round(fr, 3)] - v) > 1e-5]
                if frames:
                    out.append({'uid': u, 'object': names.get(u, u), 'channel': ch, 'frames': frames})
        return out

    def refuse(self, d, node, seq, ids, problems, code='REFUSED'):
        s = self.state
        node['refusals'] += 1
        body = {'accepted': False, 'code': code, 'problems': problems[:12], 'failure_id': d['failure_id'],
                'refusals': {'used': node['refusals'], 'left': s['bounds']['refusals'] - node['refusals']}}
        self.record('refused', {'failure_id': d['failure_id'], 'problems': problems[:12], 'submission': seq}, stage=d['stage'], node=f'{d["stage"]}|{d["gate_key"]}', ids=ids)
        if node['refusals'] >= s['bounds']['refusals']:
            self.block(node, 'REFUSALS_EXHAUSTED', {'refusals': node['refusals']}, ids)
            body['node'] = {'state': node['state'], 'why': node['why']}
        self.answer(seq, body)
        self.save()
        return body

    def handle_amend(self, sub, d, node, ids, seq):
        """AMEND: the writer corrects its own specification. Accepted only when (1) the failing check comes from a clause
        whose source is not "user", (2) nothing changes but how such clauses are met (scene_spec.amendment_check: the
        brief's part stays exactly as it was), (3) the amended specification settles the failure, measured, and (4) the
        brief's part alone does not ask for what failed, measured too. Every amendment is recorded with both specs."""
        import scene_spec as sspec
        s = self.state
        problems = []
        old = read_json(s['spec']['scene_spec_file']) if s['spec'].get('scene_spec_file') else None
        new = sub.get('spec')
        names = self.eval_result(s['head']['eval']).get('names') or {}
        uids = [o['uid'] for o in d['objects']]
        ev_ids = {e['id'] for e in d['evidence']}
        cited = [str(x) for x in sub.get('evidence') or []]
        if old is None:
            problems.append('this run has no Scene Specification, so there is nothing to amend: repair the scene or escalate')
        if not isinstance(new, dict):
            problems.append('amend needs spec: the whole amended Scene Specification')
        if not str(sub.get('reason') or '').strip():
            problems.append('amend needs reason: what in the clause is wrong, and why the brief does not ask for it')
        if not cited or not set(cited) <= ev_ids:
            problems.append(f'amend needs evidence: ids of this failure\'s evidence that show the clause is wrong ({", ".join(sorted(ev_ids))})')
        if len(s.get('amendments') or []) >= s['bounds']['amendments']:
            problems.append(f'{len(s["amendments"])} amendments were made in this run, the most there may be: what is left is for a person (escalate)')
        doubt = self.provenance_of(base_key(d['gate_key']), uids, names)
        if not doubt:
            problems.append('the failing check comes from what the brief says (a clause with source "user", or one with no source of its own): the brief is not '
                            'corrected here. Repair the scene, or escalate for a person')
        check = None
        look_evidence = None
        if not problems and isinstance(new, dict) and (old or {}).get('reference') is not None:
            new = dict(new, reference=old['reference'])     # the photo is the run's: whatever was sent for it stands aside
        if not problems:
            check = sspec.amendment_check(old, new)
            problems += check['problems']
        if not problems and (self.spec() or {}).get('photo'):
            problems += framing_needs_its_own_failure(base_key(d['gate_key']), check['changed'])
        if not problems and (self.spec() or {}).get('photo') and base_key(d['gate_key']) in FRAMING_KEYS:
            # round 9: a framing or occlusion clause of a photo-matched scene is amended only when a fresh look at the
            # photo bears it out (the failing check is one half of the evidence, the photo the other)
            supported, look_evidence = self.evidence_look(d)
            if not supported:
                problems.append('the photo does not bear the amendment out: ' + '; '.join(f'{x.get("label") or x["uid"]}: {x["why"]}' for x in look_evidence.get('objects') or [])[:500]
                                if look_evidence.get('objects') else 'the photo does not bear the amendment out: ' + str(look_evidence.get('why')))
        new_gate = brief_gate = ev_new = ev_brief = None
        if not problems:
            new_gate, brief_gate = sspec.to_gate_spec(new), sspec.to_gate_spec(sspec.brief_part(old))
            held_photo = (self.spec() or {}).get('photo')
            for g_ in (new_gate, brief_gate):
                if held_photo:
                    g_['photo'] = held_photo        # the photo is the run's: not the writer's to change
            ev_new, p1 = self.evaluate(s['head']['blend'], s['head']['step'], spec=new_gate, tag=f'amend-{seq}-new')
            ev_brief, p2 = self.evaluate(s['head']['blend'], s['head']['step'], spec=brief_gate, tag=f'amend-{seq}-brief') if not p1 else (None, None)
            if p1 or p2:
                problems.append(f'the scene could not be measured against the amended specification: {(p1 or p2).get("message")}')
            else:
                def hit(eid):
                    return [c for c in checks_of(self.eval_result(eid).get('gates')) if c['pass'] is not True and c['key'] == base_key(d['gate_key']) and set(c['objects']) & set(uids)]
                still, wanted = hit(ev_new['id']), hit(ev_brief['id'])
                if still:
                    problems.append(f'the amended specification does not settle {d["failure_id"]}: {still[0].get("say") or still[0]["key"]}')
                if wanted:
                    problems.append(f'the brief itself asks for what fails ({wanted[0].get("say") or wanted[0]["key"]}): the brief is not corrected here; repair the scene or escalate')
        if problems:
            return self.refuse(d, node, seq, ids, problems)
        n = len(s.get('amendments') or []) + 1
        scene_file, gate_file = self.root / 'spec' / f'scene-spec.a{n}.json', self.root / 'spec' / f'gate-spec.a{n}.json'
        write_whole(scene_file, new)
        write_whole(gate_file, new_gate)
        before = {k: s['spec'][k] for k in ('gate_spec_file', 'gate_spec_sha256', 'scene_spec_file', 'scene_spec_sha256')}
        s['spec'].update({'gate_spec_file': str(gate_file), 'gate_spec_sha256': sha256_text(canonical(new_gate)),
                          'scene_spec_file': str(scene_file), 'scene_spec_sha256': sha256_text(canonical(new))})
        brief_rows = self.gate_rows(ev_brief['id'])
        amendment = {'n': n, 'failure_id': d['failure_id'], 'node': f'{d["stage"]}|{d["gate_key"]}', 'reason': str(sub['reason'])[:1200], 'evidence': cited,
                     'changed': check['changed'], 'clause_source': [{k: p.get(k) for k in ('id', 'source', 'confidence')} for p in doubt][:4],
                     'before': before, 'after': {k: s['spec'][k] for k in before}, 'brief_sha256': sha256_text(canonical(sspec.brief_part(old))),
                     'brief_gates': brief_rows, 'settled': d['gate_key'], 'at_step': s['head']['step'], 'eval': ev_new['id'],
                     **({'photo_evidence': look_evidence} if look_evidence else {})}
        s.setdefault('amendments', []).append(amendment)
        given = s['spec'].get('given') or {}
        if sub.get('spec_path') and given.get('path') == sub['spec_path'] and Path(sub['spec_path']).is_file():
            given['sha256'] = sha256_file(sub['spec_path'])          # the given file edited AS this amendment: not an outside edit
        s['evals'][ev_new['id']]['step'] = s['head']['step']
        s['head']['eval'] = ev_new['id']              # the scene as it is, measured against the specification now in force
        node.update({'state': 'FIXED', 'why': 'AMENDED', 'amended': n})
        self.record('amendment', amendment, stage=d['stage'], node=amendment['node'], uids=uids, ids=ids)
        body = {'accepted': True, 'verdict': 'AMENDED', 'failure_id': d['failure_id'], 'changed': check['changed'], 'amendments_left': s['bounds']['amendments'] - n,
                'brief_still_failing': [c['key'] for g in brief_rows['gates'] for c in g['failing']][:12],
                'note': 'the specification in force is the amended one; the scene is measured against it from here, and everything the brief says still holds it'}
        self.answer(seq, body)
        self.save()
        return body

    def run_attempt(self):
        """The attempt in flight, from its application: after a kill this is run again from the same head step."""
        s = self.state
        f = s['in_flight']
        b = s['bounds']
        aid, head = f['attempt'], s['head']
        out = self.work / f'attempt-{aid}.blend'
        state_out = self.work / f'attempt-{aid}.state.json'
        for p in (out, state_out, Path(str(out) + '.partial.blend')):
            p.unlink(missing_ok=True)
        request = {'op': 'apply', 'blend': head['blend'], 'out': str(out), 'ops': f['plan'].get('ops') or None, 'code': f['plan'].get('code'),
                   'justification': f['plan'].get('justification'), 'intent': f'repair {f["failure_id"]} ({f["gate_key"]})', 'subgoal': f['node'],
                   'operation_id': f'{s["run"]}-{aid}-r{f["resumes"]}', 'session': f['ids'].get('session_id') or s['run'],
                   'trace': {k: f['ids'][k] for k in ('trace_id', 'span_id') if f['ids'].get(k)}}
        applied = problem = None
        for n in range(b['infra_retries'] + 1):
            applied, problem = self.backend.call(request, b['apply_s'], f'apply-{aid}-r{f["resumes"]}-{n}')
            if problem is None or problem['code'] not in ('BLENDER_LOST', 'TIMEOUT'):
                break
            self.record('fault', {'during': 'apply', 'try': n, **problem}, stage=f['stage'], node=f['node'], attempt=aid, ids=f['ids'])
        verification = {'attempt': aid, 'failure_id': f['failure_id'], 'before': self.gate_rows(f['before_eval']), 'after': None, 'applied': False}
        after = None
        if problem:
            verdict, reason = 'ROLLED_BACK', problem['code']
            verification['error'] = problem
        elif not applied.get('applied'):
            verdict, reason = 'ROLLED_BACK', 'NOT_APPLIED'
            refuted = (applied.get('edit') or {}).get('refuted') or []
            verification['error'] = (applied.get('edit') or {}).get('error') or (
                {'code': 'VERIFY_REFUTED', 'message': 'the operations ran, but their own checks do not hold, so the edit was reverted: ' +
                 '; '.join(f'{r.get("kind")} of {r.get("object")}: {json.dumps(r.get("actual"), default=str)[:160]}' for r in refuted[:3])} if refuted else
                {'code': (applied.get('edit') or {}).get('state'), 'message': 'the edit was not accepted'})
            verification['edit'] = {k: (applied.get('edit') or {}).get(k) for k in ('state', 'txn', 'step', 'revert', 'refuted')}
        else:
            verification['applied'] = True
            verification['edit'] = {k: (applied.get('edit') or {}).get(k) for k in ('state', 'txn', 'step', 'kept', 'notes')}
            f['phase'] = 'VERIFYING'
            self.save()
            spec_after = (f.get('spec_after') or {}).get('gate')
            after, problem = self.evaluate(out, None, diff_from=head['state_file'], state_out=str(state_out), tag=f'verify-{aid}-r{f["resumes"]}', spec=spec_after)
            if problem and problem['code'] in ('BLENDER_LOST', 'TIMEOUT'):
                self.record('fault', {'during': 'verify', **problem}, stage=f['stage'], node=f['node'], attempt=aid, ids=f['ids'])
                after, problem = self.evaluate(out, None, diff_from=head['state_file'], state_out=str(state_out), tag=f'verify-{aid}-r{f["resumes"]}-again',
                                               spec=spec_after)
            if problem:
                verdict, reason = 'ROLLED_BACK', 'VERIFY_' + problem['code']
                verification['error'] = problem
            else:
                verdict, reason = self.verify(f, applied, after, verification)
        return self.finish_attempt(verdict, reason, verification, after, applied)

    def allowed(self, touch, res):
        """What a repair of `touch` may change: those objects, their children, and what follows them by a constraint
        or a driver (an object that only moved because the one it follows was repaired is not a second change)."""
        parents = res.get('parents') or {}
        graph = (res.get('graph') or {}).get('objects') or []
        follows = {row['uid']: set(row.get('depends_on') or []) for row in graph}
        allowed = set(u for u in touch if u != SCENE)
        grew = True
        while grew:
            grew = False
            for u, p in parents.items():
                if p in allowed and u not in allowed:
                    allowed.add(u)
                    grew = True
            for u, deps in follows.items():
                if u not in allowed and deps & allowed:
                    allowed.add(u)
                    grew = True
        return allowed

    def files_changed(self):
        """The files beside the scene (its textures, caches, libraries) against what was there when the run opened.
        The loop itself writes there only at the end (the repaired copy); anything new, gone or altered meanwhile was
        done from outside, and a check that passes because of it does not count."""
        then = self.state['scene'].get('files')
        if then is None:
            return {'changed': False, 'known': False}
        now_ = files_beside(self.state['scene']['input']['path'], exclude=self.state['scene'].get('files_exclude') or ())
        added = sorted(set(now_) - set(then))
        removed = sorted(set(then) - set(now_))
        altered = sorted(p for p in set(then) & set(now_) if then[p] != now_[p])
        return {'changed': bool(added or removed or altered), 'known': True, 'added': added[:12], 'removed': removed[:12], 'altered': altered[:12]}

    def minimality(self, f, before_res, after_res, touched):
        """Did the repair change a mesh's own geometry beyond what its operations are for? {minimal, findings[…]}.
        A finding names the object, its counts and box before and after, and what the plan's operations allow."""
        kinds = set()
        for op in f['plan'].get('ops') or []:
            name = op.get('op')
            kinds.add(FOOTPRINT.get(f'{name}:{str(op.get("action") or "").lower()}', FOOTPRINT.get(name, 'same')) if not (name == 'modifier' and not op.get('apply')) else 'same')
        if f['plan'].get('code'):
            kinds.add('any')
        names_ = after_res.get('names') or before_res.get('names') or {}
        by_name_ = {n: u for u, n in names_.items()}
        recipe_targets = {op.get('uid') or by_name_.get(op.get('target')) for op in f['plan'].get('ops') or [] if op.get('op') == 'recipe' and (op.get('uid') or op.get('target'))}
        recipe_targets.discard(None)
        kinds.discard('recipe')
        allowed = 'any' if 'any' in kinds else 'fewer+faces' if {'fewer', 'faces'} <= kinds else 'fewer' if 'fewer' in kinds else 'faces' if 'faces' in kinds else 'same'
        mb, ma = before_res.get('meshes') or {}, after_res.get('meshes') or {}
        names = after_res.get('names') or {}
        findings = []
        parents_after, parents_before = after_res.get('parents') or {}, before_res.get('parents') or {}

        def family_of(u, parents=None):
            parents = parents_after if parents is None else parents
            out, todo = [u], [u]
            while todo:
                x = todo.pop()
                kids = [c for c, p in parents.items() if p == x]
                out += kids
                todo += kids
            return out

        def outer(meshes, members):
            boxes = [meshes[x]['world_box'] for x in members if (meshes.get(x) or {}).get('world_box')]
            if not boxes:
                return None
            return [[min(bx[0][i] for bx in boxes) for i in range(3)], [max(bx[1][i] for bx in boxes) for i in range(3)]]
        for t in sorted(recipe_targets):
            b = outer(mb, family_of(t, parents_before))
            after_box = outer(ma, family_of(t))
            if not b or not after_box:
                continue
            lo_, hi_ = after_box
            off = max(max(abs(lo_[i] - b[0][i]), abs(hi_[i] - b[1][i])) for i in range(3))
            tol = max(0.01, 0.01 * max(b[1][i] - b[0][i] for i in range(3)))
            if off > tol:
                findings.append({'uid': t, 'name': names.get(t), 'outer_box_changed_m': round(off, 4), 'operations_allow': 'recipe',
                                 'say': f'{names.get(t, t)}: made of its parts, but its outer box moved or grew by {off:.3f} m: a recipe keeps the object where it was and as large'})
        for u in touched:
            if u in recipe_targets or any(u in family_of(t) for t in recipe_targets):
                continue                    # judged above, as one object made of its parts
            b, a = mb.get(u), ma.get(u)
            if not b or not a:
                continue
            counts = {k: [b[k], a[k]] for k in ('verts', 'edges', 'faces') if b[k] != a[k]}
            grew = max(max(b['box'][0][i] - a['box'][0][i], a['box'][1][i] - b['box'][1][i]) for i in range(3))
            moved = max(max(abs(b['box'][0][i] - a['box'][0][i]), abs(a['box'][1][i] - b['box'][1][i])) for i in range(3))
            if not counts and moved <= 1e-4:
                continue
            ok = {'same': False,
                  'faces': set(counts) == {'faces'} and a['faces'] > b['faces'] and moved <= 1e-4,
                  'fewer': all(v[1] < v[0] for v in counts.values()) and grew <= 1e-4,
                  'fewer+faces': all(v[1] < v[0] or k == 'faces' for k, v in counts.items()) and grew <= 1e-4,
                  'any': False}[allowed]
            if not ok:
                findings.append({'uid': u, 'name': names.get(u), 'counts': counts, 'box_changed_m': round(moved, 5), 'operations_allow': allowed,
                                 'say': f'{names.get(u, u)}: its mesh changed ({", ".join(f"{k} {v[0]} → {v[1]}" for k, v in counts.items()) or "same counts"}'
                                        f'{f", box by {moved:.4f} m" if moved > 1e-4 else ""}) ' +
                                        ('by operations that are free to do anything (a modifier applied, code, join …): not a minimal repair'
                                         if allowed == 'any' else f'beyond what the plan\'s operations are for ({allowed})')})
        keys = self.key_minimality(f, before_res, after_res)
        findings += keys['findings']
        return {'minimal': not findings, 'operations_allow': allowed, 'keys': {k: v for k, v in keys.items() if k != 'findings'}, 'findings': findings}

    def key_minimality(self, f, before_res, after_res):
        """Did the repair touch animation keys it did not need to? A key is touched when it is added, removed, or moved
        in frame or value. What a repair needs: with a suggestion, exactly the keys its keyframe operations name (the gate
        named the stray keys); without one, keys of the failure's own objects at the frames its evidence names (one frame
        either side). A whole channel re-keyed to smooth one jump touches keys that were right, and is not minimal."""
        kb, ka = before_res.get('keys') or {}, after_res.get('keys') or {}
        names = after_res.get('names') or before_res.get('names') or {}
        touched = {}
        for u in sorted(set(kb) | set(ka)):
            for ch in sorted(set(kb.get(u) or {}) | set(ka.get(u) or {})):
                b = {round(fr, 3): v for fr, v in (kb.get(u) or {}).get(ch) or []}
                a = {round(fr, 3): v for fr, v in (ka.get(u) or {}).get(ch) or []}
                for fr in sorted(set(b) | set(a)):
                    what = 'added' if fr not in b else 'removed' if fr not in a else 'changed' if abs(a[fr] - b[fr]) > 1e-5 else None
                    if what:
                        touched.setdefault(u, {}).setdefault(ch, []).append((fr, what))
        if not touched:
            return {'touched': 0, 'judged_by': None, 'findings': []}
        ops = [o for o in (f.get('suggestion_ops') or []) if isinstance(o, dict) and o.get('op') == 'keyframe']
        if ops:
            need, judged = set(), 'the suggested keyframe operations'
            for o in ops:
                uid = o.get('uid') or next((u for u, n in names.items() if n == o.get('target')), None)
                path = KEY_PATH.get(str(o.get('path')), str(o.get('path')))
                idx = o.get('index')
                frames = [k.get('frame') for k in o.get('keys') or []] or [o.get('frame')]
                for fr in frames:
                    if fr is not None:
                        need.add((uid, path, None if idx is None or int(idx) < 0 else int(idx), round(float(fr), 3)))
            def needed(u, ch, fr):
                path, _, i = ch.rpartition('[')
                i = int(i.rstrip(']')) if i.rstrip(']').isdigit() else None
                return (u, path, i, fr) in need or (u, path, None, fr) in need
        else:
            frames = f.get('evidence_frames') or []
            if not frames:
                return {'touched': sum(len(v) for c in touched.values() for v in c.values()), 'judged_by': None,
                        'note': 'the failure names no frames and no keys: which keys a repair needs is not known, so keys are not judged', 'findings': []}
            lo, hi = min(frames) - 1, max(frames) + 1
            own = set(f.get('uids') or [])
            parents = before_res.get('parents') or {}
            for u in list(own):             # a part that jumps because what carries it is keyed: the keys are its carrier's
                seen = set()
                while parents.get(u) and u not in seen:
                    seen.add(u)
                    u = parents[u]
                    own.add(u)
            judged = f'the failure\'s own objects at frames {lo:g}–{hi:g}'
            def needed(u, ch, fr):
                return u in own and lo <= fr <= hi
        findings = []
        total = 0
        for u, chans in touched.items():
            extra = {ch: [(fr, w) for fr, w in v if not needed(u, ch, fr)] for ch, v in chans.items()}
            extra = {ch: v for ch, v in extra.items() if v}
            total += sum(len(v) for v in chans.values())
            if not extra:
                continue
            n = sum(len(v) for v in extra.values())
            where = '; '.join(f'{ch} at {len(v)} frame(s) {v[0][0]:g}–{v[-1][0]:g} ({", ".join(sorted({w for _, w in v}))})' for ch, v in list(extra.items())[:4])
            findings.append({'uid': u, 'name': names.get(u), 'keys_not_needed': n, 'channels': {ch: {'frames': [fr for fr, _ in v][:24], 'what': sorted({w for _, w in v})} for ch, v in extra.items()},
                             'judged_by': judged,
                             'say': f'{names.get(u, u)}: {n} animation key(s) touched that the repair did not need ({where}); what it needed: {judged}'})
        return {'touched': total, 'judged_by': judged, 'findings': findings}

    def verify(self, f, applied, after, verification):
        """VERIFY: before and after, by measure. Returns (verdict, reason) and fills the Verification."""
        s = self.state
        before_res, after_res = self.eval_result(f['before_eval']), self.eval_result(after['id'])
        vb, va = verdicts(checks_of(before_res.get('gates'))), verdicts(checks_of(after_res.get('gates')))
        fb, fa = {i for i, v in vb.items() if v is not True}, {i for i, v in va.items() if v is not True}
        pb = {i for i, v in vb.items() if v is True}
        key = f['gate_key']
        node_before = sorted(i for i in fb if in_node(i, key))
        node_after = sorted(i for i in fa if in_node(i, key))
        # What a repair may not do is break what was done: a stage that passed, or another check of the stage it works in.
        # A check of a LATER stage that does not pass yet was never accepted; when it starts to fail because the repair
        # removed what hid it (a camera that a faulty constraint happened to aim at the table), that failure is exposed,
        # not caused: it is reported, and it is that stage's to repair.
        order = [st['id'] for st in s['stages']]
        stage_before = self.stage_states(f['before_eval'])
        later_open = {st for st in order if order.index(st) > order.index(f['stage']) and stage_before[st] != 'PASS'}
        exposed = sorted(i for i in fa - fb if self.stage_of_key(i.split('|', 1)[0]) in later_open)
        if base_key(key) in FIRST:
            # every other judged finding was about the wrong side while the layout was mirrored: what the next look
            # finds on the mirrored-back layout is exposed, not broken by the mirror (Test A round 10 run 13: the mirror
            # fixed photo.mirrored, the viewpoint and two objects, and was rolled back for a chair the look saw anew)
            exposed = sorted(set(exposed) | {i for i in fa - fb if i.split('|', 1)[0].startswith(JUDGED) and base_key(i.split('|', 1)[0]) not in FIRST})
        new = sorted(i for i in fa - fb if i not in exposed)
        fresh_ = after_res.get('diff') or {}
        scene_changes_ = [k for k in ('render', 'frames', 'resolution', 'world', 'lights') if changed_section(fresh_.get(k))]
        allowed_ = self.allowed(f['reflection']['touch'], after_res) | self.allowed(f['reflection']['touch'], before_res)
        noise = [] if self.off('noise') else self.look_noise(new, before_res, after_res, fresh_, allowed_, scene_changes_)
        unlooked = [i for i in new if i.startswith('photo.looked|')]      # not judged at all: neither a failure nor a pass (below)
        new = [i for i in new if i not in noise and i not in unlooked]
        regressed = [i for i in new if i in pb]
        checks_b = [c for c in checks_of(before_res.get('gates')) if in_node(c['id'], key) and c['pass'] is not True]
        checks_a = [c for c in checks_of(after_res.get('gates')) if in_node(c['id'], key) and c['pass'] is not True]
        bad_b, bad_a = max((badness(c) for c in checks_b), default=0.0), max((badness(c) for c in checks_a), default=0.0)
        # the diff, recomputed by the second Blender from the two files, against what the edit itself reported
        told, fresh = applied.get('diff') or {}, after_res.get('diff') or {}
        problems = []
        if applied.get('snapshot_sha256') != after_res.get('snapshot_sha256'):
            problems.append({'what': 'snapshot', 'edit': applied.get('snapshot_sha256'), 'file': after_res.get('snapshot_sha256')})
        if after_res.get('diff_from_snapshot') != f['from_snapshot']:
            problems.append({'what': 'from_snapshot', 'record': f['from_snapshot'], 'file': after_res.get('diff_from_snapshot')})
        differing = sorted(k for k in (set(told) | set(fresh)) - {'link'} if told.get(k) != fresh.get(k))
        if differing:
            problems.append({'what': 'diff', 'fields': differing, 'edit_touched': told.get('touched'), 'file_touched': fresh.get('touched')})
        touch = f['reflection']['touch']
        allowed = self.allowed(touch, after_res) | self.allowed(touch, before_res)
        touched = fresh.get('touched') or []
        if f['plan'].get('ops') and all(o.get('op') == 'mirror_layout' for o in f['plan']['ops']):
            allowed |= set(touched)         # the whole layout is the operation's (its minimality: no mesh changed)
        made = set(fresh.get('added') or [])
        outside = [u for u in touched if u not in allowed and not (u in made and key in MAY_MAKE)]
        scene_changes = [k for k in ('render', 'frames', 'resolution', 'world', 'lights') if changed_section(fresh.get(k))]
        if scene_changes and SCENE not in touch:
            outside += [f'scene:{k}' for k in scene_changes]        # scene settings changed by a repair that declared only objects
        names = after_res.get('names') or {}
        verification.update({
            'after': self.gate_rows(after['id']),
            'node': {'before': {'failing': len(node_before), 'measure': round(bad_b, 6)}, 'after': {'failing': len(node_after), 'measure': round(bad_a, 6)}},
            'fixed': sorted(fb - fa), 'still_failing': node_after, 'new_failures': new, 'regressed': regressed, 'exposed': exposed,
            'touched': [{'uid': u, 'name': names.get(u) or (before_res.get('names') or {}).get(u)} for u in touched],
            'outside_touch': outside, 'carried': sorted(u for u in touched if u in allowed and u not in touch),
            **({'look_disagreements': noise, 'look_note': 'judged failures on what this repair could not change (the reviewer saw an unchanged thing '
                                                          'differently): recorded, not counted'} if noise else {}),
            **({'looked': {'before': self.looked(f['before_eval']), 'after': self.looked(after['id'])}} if base_key(key).startswith(JUDGED) else {}),
            'scene_changes': scene_changes,
            'minimality': self.minimality(f, before_res, after_res, touched),
            'files_beside_the_scene': self.files_changed(),
            'consistency': {'consistent': not problems, 'problems': problems},
            'diff': {k: fresh.get(k) for k in ('touched', 'added', 'removed', 'values', 'camera_values', 'render', 'frames') if fresh.get(k)},
            'signature_after': signature(f['stage'], base_key(key), checks_a) if checks_a else None})
        if problems:
            return 'ROLLED_BACK', 'DIFF_INCONSISTENT'
        if base_key(key).startswith(JUDGED) and not regressed and not new and not self.looked(after['id']):
            return 'ROLLED_BACK', 'VERIFY_NOT_LOOKED'     # nothing judged the result: no failure of the photo stage is fixed by not looking
        if (regressed or new) and not self.off('regression'):
            return 'ROLLED_BACK', 'REGRESSION' if regressed else 'NEW_FAILURE'
        if outside and not self.off('outside'):
            return 'ROLLED_BACK', 'OUTSIDE_TOUCH'
        if verification['files_beside_the_scene']['changed']:
            return 'ROLLED_BACK', 'FILES_CHANGED'        # an asset made up (or altered) while the run was open is not a repair of the scene
        if not verification['minimality']['minimal'] and f.get('suggested') and not self.off('minimality'):
            return 'ROLLED_BACK', 'NON_MINIMAL'         # a typed minimal repair was at hand, and this changed more than it would have
        ratio = s['bounds']['improve_ratio']
        improved = len(node_after) < len(node_before) or (bad_b > 0 and (bad_b - bad_a) / bad_b >= ratio)
        if not node_after:
            return 'COMMITTED', 'FIXED'
        if improved:
            return 'COMMITTED', 'IMPROVED'
        return 'ROLLED_BACK', 'NO_IMPROVEMENT'

    def finish_attempt(self, verdict, reason, verification, after, applied):
        s = self.state
        f = s['in_flight']
        b = s['bounds']
        aid = f['attempt']
        node = self.node(f['stage'], f['gate_key'])
        out = self.work / f'attempt-{aid}.blend'
        state_out = self.work / f'attempt-{aid}.state.json'
        verification.update({'verdict': verdict, 'reason': reason})
        node['attempts'] += 1
        sig = verification.get('signature_after') if verification.get('applied') and after is not None else f['before_signature']
        if verdict == 'COMMITTED' and reason == 'FIXED':
            sig = None
        repeated = sig is not None and sig in node['signatures']
        if sig is not None:
            node['signatures'].append(sig)
        node['plans'].append({'sha256': f['plan']['sha256'], 'attempt': aid, 'verdict': verdict, 'reason': reason})
        node['no_improvement'] = 0 if verdict == 'COMMITTED' else node['no_improvement'] + 1
        vseq = self.record('verification', verification, stage=f['stage'], node=f['node'], attempt=aid,
                           uids=f['uids'] + [t['uid'] for t in verification.get('touched') or []], ids=f['ids'])
        checkpoint = None
        if verdict == 'COMMITTED':
            n = s['head']['step'] + 1
            blend, state_file = self.work / f'step-{n:04d}.blend', self.work / f'step-{n:04d}.state.json'
            os.replace(out, blend)
            os.replace(state_out, state_file)
            step = {'step': n, 'blend': str(blend), 'sha256': applied['out_sha256'], 'snapshot': after['snapshot'], 'state_file': str(state_file),
                    'from_step': f['from_step'], 'attempt': aid, 'kind': 'repair', 'committed': now(), 'node': f['node'],
                    **({'non_minimal': [x['say'] for x in verification['minimality']['findings']]} if not (verification.get('minimality') or {'minimal': True})['minimal'] else {})}
            s['steps'].append(step)
            s['head'] = {**{k: step[k] for k in ('step', 'blend', 'sha256', 'snapshot', 'state_file')}, 'eval': after['id']}
            s['evals'][after['id']]['step'] = n
            s['lineage'].append(after['snapshot'])
            if f.get('spec_after'):
                self.commit_spec(f['spec_after'], f, vseq)
            changed = {t['uid'] for t in verification.get('touched') or []}
            for k_, n_ in s['nodes'].items():
                if n_['state'] == 'SETTLED' and str(n_['gate_key']).partition('#')[2] in changed:
                    n_.update({'state': 'OPEN', 'why': 'REOPENED', 'reopened_by': aid})
                    self.record('reopened', {'node': k_, 'by_attempt': aid, 'note': 'a repair changed the object a settled finding is about: it is judged again'},
                                stage=n_['stage'], node=k_, attempt=aid, ids=f['ids'])
            checkpoint = self.checkpoint_of(f['stage'])
            self.record('commit', {'attempt': aid, 'reason': reason, 'step': step, 'verification': vseq, 'checkpoint': checkpoint},
                        stage=f['stage'], node=f['node'], attempt=aid, uids=f['uids'], ids=f['ids'])
            if reason == 'FIXED':
                node['state'] = 'FIXED'
                self.learn(f, verification, vseq, step)
        else:
            # the head step was never touched: dropping the copy is the rollback. The copy is kept aside as evidence.
            kept = None
            if out.exists():
                rejected = self.work / 'rejected'
                rejected.mkdir(exist_ok=True)
                kept = rejected / out.name
                os.replace(out, kept)
                state_out.unlink(missing_ok=True)
                for old in sorted(rejected.glob('attempt-*.blend'), key=lambda p: p.stat().st_mtime)[:-6]:
                    old.unlink(missing_ok=True)
            self.record('rollback', {'attempt': aid, 'reason': reason, 'to_step': s['head']['step'], 'to_snapshot': s['head']['snapshot'],
                                     'head_file_sha256': sha256_file(s['head']['blend']), 'head_file_intact': sha256_file(s['head']['blend']) == s['head']['sha256'],
                                     'rejected_copy': str(kept) if kept else None, 'verification': vseq},
                        stage=f['stage'], node=f['node'], attempt=aid, uids=f['uids'], ids=f['ids'])
            if reason not in ('FIXED', 'IMPROVED') and verification.get('applied'):
                self.unlearn(f, verification, vseq)
        if node['state'] == 'OPEN':
            if repeated:
                self.block(node, 'REPEATED_SIGNATURE', {'signature': sig, 'attempt': aid}, f['ids'])
            elif node['no_improvement'] >= b['no_improvement']:
                self.block(node, 'NO_IMPROVEMENT', {'attempts_without_improvement': node['no_improvement']}, f['ids'])
            elif node['attempts'] >= b['attempts']:
                self.block(node, 'ATTEMPTS_EXHAUSTED', {'attempts': node['attempts']}, f['ids'])
        body = {'accepted': True, 'attempt': aid, 'failure_id': f['failure_id'], 'verdict': verdict, 'reason': reason,
                'verification': {k: verification.get(k) for k in ('applied', 'node', 'fixed', 'still_failing', 'new_failures', 'regressed', 'exposed', 'outside_touch', 'carried', 'minimality', 'files_beside_the_scene',
                                                                  'touched', 'consistency', 'error', 'edit')},
                'reflection_confidence': f['reflection']['confidence'],
                'node': {'state': node['state'], 'why': node.get('why'), 'attempts_used': node['attempts'], 'attempts_left': max(0, b['attempts'] - node['attempts'])},
                **({'checkpoint': {k: checkpoint[k] for k in ('step', 'blend', 'scene_snapshot')}} if checkpoint else {'rolled_back_to': {'step': s['head']['step'], 'scene_snapshot': s['head']['snapshot']}})}
        s['in_flight'] = None
        s['diagnoses'] = {}
        self.answer(f['submission'], body)
        self.save()
        return body

    # ---- Memory: a lesson only from a verified repair ------------------------------------------------------------------
    def pattern_of(self, f):
        ops = sorted({o.get('op') for o in f['plan'].get('ops') or []} | ({'code'} if f['plan'].get('code') else set()))
        return {'gate_key': base_key(f['gate_key']), 'error_class': f['reflection']['error_class'], 'ops': ops}

    def learn(self, f, verification, vseq, step):
        s = self.state
        pattern = self.pattern_of(f)
        before_res = self.eval_result(f['before_eval'])
        graph = {row['uid']: row for row in ((before_res.get('graph') or {}).get('objects') or [])}
        row = {'schema': LESSON_SCHEMA, 'event': 'verified_repair', 'lesson_id': sha256_text(canonical(pattern))[:16], 'at': now(), 'pattern': pattern,
               'fix': generalize(f['plan'].get('ops') or []),
               'evidence': {'run': s['run'], 'mission': s.get('mission'), 'scene': s['scene']['name'], 'scene_lineage': s['lineage'][0], 'attempt': f['attempt'],
                            'failure_id': f['failure_id'], 'verification_record': vseq, 'records': str(self.root / 'records.jsonl'),
                            'before': verification['node']['before'], 'after': verification['node']['after'],
                            'gate_rows': {'before': [g for g in verification['before']['gates'] if g['gate'] == f['gate_key'].split('.')[0]],
                                          'after': [g for g in verification['after']['gates'] if g['gate'] == f['gate_key'].split('.')[0]]},
                            'step': step['step'], 'scene_snapshot': step['snapshot'], 'ids': f['ids']},
               'versions': s['versions'],
               'conditions': {'stage': f['stage'], 'object_types': sorted({graph[u]['type'] for u in f['uids'] if u in graph}),
                              'placed_by': sorted({c['type'] for u in f['uids'] if u in graph for c in graph[u].get('constraints') or []}),
                              'animated': sorted(u for u in f['uids'] if u in graph and ((graph[u].get('animation') or {}).get('keyframes') or 0)) != [],
                              'reflection_confidence': f['reflection']['confidence']['effective']}}
        append_line(self.lessons_file(), row)
        lesson = self.lessons().get(row['lesson_id'])
        self.record('lesson', {'lesson_id': row['lesson_id'], 'pattern': pattern, 'fix': row['fix'], 'trust': lesson['trust'], 'verified_repairs': len(lesson['evidence']),
                               'scenes': len(lesson['scenes']), 'store': str(self.lessons_file())}, stage=f['stage'], node=f['node'], attempt=f['attempt'], ids=f['ids'])

    def unlearn(self, f, verification, vseq):
        """A repair of a known pattern that did not hold: counter-evidence, so that chance is not kept as a rule."""
        pattern = self.pattern_of(f)
        lid = sha256_text(canonical(pattern))[:16]
        if lid in self.lessons():
            append_line(self.lessons_file(), {'schema': LESSON_SCHEMA, 'event': 'failed_repair', 'lesson_id': lid, 'at': now(), 'pattern': pattern,
                                              'evidence': {'run': self.state['run'], 'scene': self.state['scene']['name'], 'scene_lineage': self.state['lineage'][0],
                                                           'attempt': f['attempt'], 'reason': verification.get('reason'), 'verification_record': vseq},
                                              'versions': self.state['versions']})

    # ---- the run ------------------------------------------------------------------------------------------------------------
    def recover(self):
        """Taken up again: the head step's file is what its record says, or the newest step whose file is; an attempt
        that was in flight is applied again from there."""
        s = self.state
        if not s['head']:
            return
        intact = None
        for step in reversed(s['steps']):
            if Path(step['blend']).is_file() and sha256_file(step['blend']) == step['sha256']:
                intact = step
                break
        if intact is None:
            raise LoopError('CHECKPOINT_MISSING', 'no step file of this run is what its record says: nothing to continue from')
        if intact['step'] != s['head']['step']:
            lost = s['head']['step']
            s['steps'] = [x for x in s['steps'] if x['step'] <= intact['step']]
            s['head'] = {k: intact[k] for k in ('step', 'blend', 'sha256', 'snapshot', 'state_file')}
            for node in s['nodes'].values():
                if node['state'] == 'FIXED':
                    node['state'] = 'OPEN'              # what a lost step fixed is measured again
            s['in_flight'] = None
            s['diagnoses'] = {}
            s['stage_commits'] = {k: v for k, v in s['stage_commits'].items() if v['step'] <= intact['step']}
            self.record('resume', {'checkpoint_restore': True, 'lost_step': lost, 'restored_step': intact['step'], 'restored_snapshot': intact['snapshot'],
                                   'why': f'the file of step {lost} is missing or changed'}, ids=s.get('ids'))
            self.save()
        f = s.get('in_flight')
        if f:
            f['resumes'] += 1
            self.record('resume', {'attempt': f['attempt'], 'phase': f['phase'], 'from_step': s['head']['step'], 'from_snapshot': s['head']['snapshot'], 'resumes': f['resumes'],
                                   'head_file_intact': True}, stage=f['stage'], node=f['node'], attempt=f['attempt'], ids=f['ids'])
            if f['resumes'] > s['bounds']['resumes'] and f.get('kind') != 'build':
                self.ensure_head_eval()
                self.finish_attempt('ROLLED_BACK', 'LOST_REPEATEDLY', {'attempt': f['attempt'], 'failure_id': f['failure_id'], 'before': self.gate_rows(f['before_eval']),
                                                                       'after': None, 'applied': False, 'error': {'code': 'LOST_REPEATEDLY', 'message': f'the worker was lost {f["resumes"]} times in this attempt'}},
                                    None, None)
            elif f.get('kind') == 'build':
                self.ensure_head_eval()
                self.run_build()
            else:
                f['phase'] = 'APPLYING'
                self.save()
                self.ensure_head_eval()
                self.run_attempt()

    def check_budget(self):
        s = self.state
        t = self.clock()
        if t > s['budget']['deadline']:
            for node in s['nodes'].values():
                if node['state'] in ('OPEN', 'AMENDABLE') and self.failing(s['head']['eval']).get((node['stage'], node['gate_key'])):
                    self.block(node, 'BUDGET_EXHAUSTED', {'run_s': s['bounds']['run_s']})
            return True
        for node in s['nodes'].values():
            if node['state'] in ('OPEN', 'AMENDABLE') and node.get('first_seen') and t - node['first_seen'] > s['bounds']['node_s'] and \
                    self.failing(s['head']['eval']).get((node['stage'], node['gate_key'])):
                self.block(node, 'BUDGET_EXHAUSTED', {'node_s': s['bounds']['node_s']})
        return False

    def advance(self, until_stage=None, wait=None, poll=0.5, should_stop=None):
        """Run until the run ends, `until_stage` is settled (passes, or everything left in it is for a person), or
        `wait` says not to wait for a submission. Returns the status."""
        s = self.state
        if s['status'] in TERMINAL:
            return self.status()
        if not s['head']:
            self.open_scene()
        self.recover()
        order = [st['id'] for st in s['stages']]
        while s.get('phase') == 'BUILD':
            if should_stop and should_stop():
                raise Stopped()
            self.ensure_head_eval()
            if self.clock() > s['budget']['deadline'] or s['build']['edits'] >= s['bounds']['build_edits'] or s['build']['refusals'] >= s['bounds']['build_refusals']:
                s['phase'] = 'REPAIR'            # the budget of the build is spent: what is there is measured as it is
                self.record('built', {'by': 'bound', 'edits': s['build']['edits'], 'refusals': s['build']['refusals']}, ids=s.get('ids'))
                self.save()
                break
            s['pending'] = {'stage': 'build', 'failures': [], 'since': (s.get('pending') or {}).get('since') or now()}
            s['status'] = 'WAITING'
            self.save()
            sub = self.next_submission()
            while sub is None:
                if wait is False:
                    return self.status()
                if should_stop and should_stop():
                    raise Stopped()
                if self.clock() > s['budget']['deadline']:
                    break
                time.sleep(poll)
                sub = self.next_submission()
            if sub is None:
                continue
            s['status'] = 'RUNNING'
            self.watch_outside()
            self.handle_build(sub)
        if until_stage == 'build':
            s['pending'] = None
            s['status'] = 'RUNNING'
            self.save()
            return self.status()
        while True:
            if should_stop and should_stop():
                raise Stopped()
            ev = self.ensure_head_eval()
            self.check_budget()
            self.clear_nodes(ev['id'])
            states = self.stage_states(ev['id'])
            self.commit_stages(states)
            current = next((st for st in order if states[st] == 'OPEN'), None)
            if until_stage is not None and (current is None or order.index(current) > order.index(until_stage)):
                s['pending'] = None
                s['status'] = 'RUNNING'
                self.save()
                return self.status()
            if current is None:
                return self.finish(states)
            diagnoses = self.diagnose(ev['id'], current)
            s['diagnoses'] = {d['failure_id']: d for d in diagnoses}
            s['pending'] = {'stage': current, 'failures': [d['failure_id'] for d in diagnoses], 'since': (s.get('pending') or {}).get('since') if (s.get('pending') or {}).get('stage') == current else now()}
            s['status'] = 'WAITING'
            self.save()
            sub = self.next_submission()
            while sub is None:
                if wait is False:
                    return self.status()
                if should_stop and should_stop():
                    raise Stopped()
                if self.clock() > s['budget']['deadline'] or any(n['state'] in ('OPEN', 'AMENDABLE') and n.get('first_seen') and self.clock() - n['first_seen'] > s['bounds']['node_s']
                                                                  for n in s['nodes'].values()):
                    break
                time.sleep(poll)
                sub = self.next_submission()
            if sub is None:
                continue                    # a budget ran out: the top of the loop blocks what it must
            s['status'] = 'RUNNING'
            self.watch_outside()
            self.handle(sub)

    def finish(self, states):
        s = self.state
        blocked = [n for n in s['nodes'].values() if n['state'] in ('BLOCKED', 'ESCALATED')]
        final = None
        ok = all(v == 'PASS' for v in states.values())
        # the folder gets a file only from a run that is DONE (and committed something): a BLOCKED run's scene stays the
        # loop's own (head, in the run's state directory) for a person to look at; the folder file is output, never input
        if ok and s['scene'].get('export') and len(s['steps']) > 1:
            res, problem = self.backend.call({'op': 'export', 'blend': s['head']['blend'], 'out': s['scene']['export'], 'same_paths': True}, s['bounds']['observe_s'], 'export')
            final = {'blend': s['scene']['export'], 'sha256': res['out_sha256'], 'snapshot': res['snapshot_sha256']} if res else {'error': problem}
            if res and res['snapshot_sha256'] not in s['lineage_inputs']:
                s['lineage_inputs'].append(res['snapshot_sha256'])      # the file this run made is this run's scene too
            if res:
                final['own'] = {'blend': s['head']['blend'], 'sha256': s['head']['sha256']}
        s['status'] = 'DONE' if ok else 'BLOCKED'
        s['why'] = None if ok else 'NEEDS_PERSON: ' + '; '.join(f'{n["stage"]}|{n["gate_key"]} ({n["why"]})' for n in blocked)
        s['pending'] = None
        s['diagnoses'] = {}
        s['final'] = final
        self.watch_outside()
        self.record('done' if ok else 'blocked', {'status': s['status'], 'why': s['why'], 'stages': states, 'final': final, 'checkpoint': self.checkpoint_of('final'),
                                                  'gates': self.gate_rows(s['head']['eval']), 'steps': len(s['steps']) - 1,
                                                  'blocked_nodes': [{'node': f'{n["stage"]}|{n["gate_key"]}', 'why': n['why'], 'attempts': n['attempts']} for n in blocked],
                                                  'settled_as_noise': [{'node': f'{n["stage"]}|{n["gate_key"]}', 'attempts': n['attempts'], 'after': n.get('settled_after')}
                                                                       for n in s['nodes'].values() if n['state'] == 'SETTLED']},
                    ids=s.get('ids'))
        self.save()
        return self.status()

    # ---- what a caller sees --------------------------------------------------------------------------------------------
    def status(self, brief=False):
        s = self.state
        head = s.get('head') or {}
        eid = head.get('eval')
        states = self.stage_states(eid) if eid and eid in s['evals'] else {}
        diagnoses = list((s.get('diagnoses') or {}).values())
        out = {'run': s.get('mission') or s['run'], 'scene': s['scene']['name'], 'status': s['status'], 'why': s.get('why'),
               'stage': (s.get('pending') or {}).get('stage'),
               'stages': [{'id': st['id'], 'state': states.get(st['id'], 'UNMEASURED')} for st in s['stages']],
               'head': {'step': head.get('step'), 'scene_snapshot': head.get('snapshot'), 'blend': head.get('blend')},
               'attempts': s['seq']['attempt'], 'repairs_committed': len(s['steps']) - 1 if s['steps'] else 0,
               'in_flight': {k: s['in_flight'][k] for k in ('attempt', 'failure_id', 'phase')} if s.get('in_flight') else None}
        if s.get('phase') == 'BUILD' and s['status'] not in TERMINAL:
            res = self.eval_result(eid) if eid and eid in s['evals'] else {}
            out['phase'] = 'BUILD'
            out['objects'] = {n: u for u, n in sorted((res.get('names') or {}).items(), key=lambda kv: kv[1])}
            out['build'] = {'edits_used': s['build']['edits'], 'edits_left': s['bounds']['build_edits'] - s['build']['edits']}
            out['expect'] = ('The scene is being built from nothing. Send op "build" {intent, ops: [typed operations]} (several objects per edit are fine; an edit Blender '
                             'does not accept changes nothing and says why). Building adds: an edit that changes or removes keys an earlier edit set is refused (that '
                             'is a repair). Nothing is measured while building. When everything is there send op "built": every stage is then measured and what fails '
                             'comes back as failures to repair, each verified and rolled back if it gets worse.')
        if diagnoses:
            out['failures'] = [brief_diagnosis(d) for d in diagnoses] if brief else diagnoses
            out['expect'] = ('For ONE of these failures send op "repair" with its failure_id, a reflection {stage, error_class: understanding|operation|acceptance_criteria, '
                             'cause, evidence: [ids from its evidence], alternatives, history, local: true|false, touch: [uids the repair may change; "scene" for scene settings], '
                             'may_break: [...], next_check: [gate keys, including this one], confidence} and a plan {ops: [typed operations on objects in touch]}. '
                             'The result is verified by measurement and committed or rolled back here; the next failures come back with it. '
                             'If it must not be repaired here (the specification is wrong, or a person must decide), send op "escalate" with the reflection and a reason.')
        flagged = [{'attempt': st['attempt'], 'node': st.get('node'), 'findings': st['non_minimal']} for st in s['steps'] if st.get('non_minimal')]
        if flagged:
            out['committed_but_not_minimal'] = flagged      # held by every gate, yet changed more than a repair of that kind needs: a person should look
        blocked = [{'node': k, 'state': n['state'], 'why': n['why'], 'attempts': n['attempts'], 'failure_id': n.get('failure_id')} for k, n in s['nodes'].items() if n['state'] in ('BLOCKED', 'ESCALATED')]
        if blocked:
            out['for_a_person'] = blocked
        settled = [{'node': k, 'after': n.get('settled_after'), 'attempts': n['attempts']} for k, n in s['nodes'].items() if n['state'] == 'SETTLED']
        if settled:
            out['settled_as_noise'] = settled
        if s.get('outside_edits'):
            out['outside_edits'] = [{k: e.get(k) for k in ('what', 'path', 'expected_sha256', 'found_sha256', 'at_step', 'note')} for e in s['outside_edits']][-8:]
        if s.get('amendments'):
            out['amendments'] = [{k: a.get(k) for k in ('n', 'failure_id', 'changed', 'reason')} for a in s['amendments']]
        if s['status'] in TERMINAL:
            out['final'] = s.get('final')
            if s['status'] != 'DONE':
                out['scene_of_the_run'] = {'blend': (s.get('head') or {}).get('blend'), 'sha256': (s.get('head') or {}).get('sha256'),
                                           'note': 'a run that did not pass writes nothing into the scene\'s folder: its scene is this copy, for a person'}
                out['expect'] = 'The run ended without a pass: report it as it is (what was repaired, what is left for a person and why); do not start another run on this scene.'
            elif not s.get('final'):
                out['expect'] = 'Every gate passes on the scene as it was given: nothing was changed and no file was written.'
            elif s['scene']['input'].get('new'):
                out['expect'] = 'Every gate passes: the scene that was built is the file at final.blend. A Geometry Package of it is made with op "export" {out}.'
            else:
                out['expect'] = ('Every gate passes: the repaired scene is the NEW file at final.blend. The file that was given is unchanged, and replacing it is its '
                                 'owner\'s decision, not part of the repair: report what was repaired and where the result is.')
        if eid and eid in s['evals']:
            out['acceptance'] = self.signals(eid)
        out['budget'] = {'seconds_left': max(0, round(s['budget']['deadline'] - self.clock()))}
        return out


STAGE_ORDER = [name for name, _ in STAGES]
SAME_ERROR = {'geometry.material': 'output.external_assets'}


ASSET_EXT = {'.png', '.jpg', '.jpeg', '.exr', '.tif', '.tiff', '.tga', '.hdr', '.bmp', '.webp', '.dds', '.psd', '.mp4', '.mov', '.avi', '.mkv', '.webm',
             '.ogg', '.wav', '.mp3', '.flac', '.abc', '.vdb', '.usd', '.usda', '.usdc', '.usdz', '.obj', '.fbx', '.ply', '.stl', '.glb', '.gltf', '.bin', '.dae',
             '.svg', '.ttf', '.otf', '.osl', '.cube', '.ies'}


def files_beside(blend, limit=4000, exclude=()):
    """{relative path: [size, sha256 | mtime]} of the files beside the scene that a scene can USE (textures, media,
    caches, geometry, fonts): a specification or notes saved there are not the scene's (round 7: a spec file saved beside
    the scene rolled a repair back), nor are the paths in `exclude` (the photo)."""
    root = Path(blend).resolve().parent
    skip = [Path(x).resolve() for x in exclude or ()]
    out = {}
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(n for n in dirs if not n.startswith('.') and not any((Path(d) / n).resolve() == s for s in skip))
        for n in sorted(names):
            p = Path(d) / n
            if p.suffix.lower() not in ASSET_EXT or n.startswith('.') or p.is_symlink() or any(p.resolve() == s for s in skip):
                continue
            try:
                st = p.stat()
                out[str(p.relative_to(root))] = [st.st_size, sha256_file(p) if st.st_size <= 8_000_000 else f'mtime:{st.st_mtime_ns}']
            except OSError:
                continue
            if len(out) >= limit:
                return out
    return out


FRAMING_KEYS = ('camera.in_frame', 'camera.visible', 'camera.occlusion_order')


def framing_needs_its_own_failure(key, changed):
    """Framing and occlusion of a photo-matched scene change only to settle a framing or occlusion failure, where a fresh
    look must bear the change out (round 9, Test A run 6: an amendment for camera.aim loosened the framing too, and no
    look was asked). [] or the problem."""
    touched = [c for c in changed if c.startswith('camera.framing') or c == 'occlusion']
    if touched and key not in FRAMING_KEYS:
        return [f'this amendment settles {key} but also changes {", ".join(touched)}: framing and occlusion change only to settle a failing framing or '
                'occlusion check, where the photo is asked; amend them there']
    return []


def reference_paths(scene_spec):
    """What a photo reference brings beside a scene and the scene never uses: the photo itself."""
    ref = (scene_spec or {}).get('reference') or {}
    return [str(ref['image'])] if ref.get('image') else []


def scene_identity(names):
    """One hash for a scene's set of object uids."""
    return sha256_text(canonical(sorted(names)))


def unique_ops(ops):
    seen, out = set(), []
    for op in ops:
        k = canonical(op)
        if k not in seen:
            seen.add(k)
            out.append(op)
    return out


def changed_section(value):
    if not value:
        return False
    if isinstance(value, dict):
        if 'changed' in value:
            return bool(value['changed'])
        if 'from' in value and 'to' in value:
            return value['from'] != value['to']
        return any(changed_section(v) for v in value.values())
    return bool(value)


def compact_row(row):
    """A scene-graph row as a Diagnosis carries it."""
    anim = row.get('animation') or {}
    return {'uid': row['uid'], 'name': row['name'], 'type': row['type'], 'semantic_type': row.get('semantic_type'), 'parent': row.get('parent'),
            'location': row.get('location'), 'rotation_quat': row.get('rotation_quat'), 'scale': row.get('scale'), 'dimensions': row.get('dimensions'),
            'children': len(row.get('children') or []),
            'constraints': [{'name': c.get('name'), 'type': c.get('type'), 'target': c.get('target') or c.get('target_uid'), 'enabled': c.get('enabled', not c.get('mute', False))}
                            for c in row.get('constraints') or []][:8],
            'animation': {'keyframes': anim.get('keyframes'), 'frame_range': anim.get('frame_range'),
                          'channels': [f'{c.get("path")}[{c.get("index")}]' for c in anim.get('channels') or []][:12]} if anim else None}


def brief_diagnosis(d):
    return {k: d[k] for k in ('failure_id', 'stage', 'gate_key', 'objects', 'metric', 'failing_checks', 'evidence', 'suspected_cause', 'confidence', 'suggestion',
                              'related', 'may_affect', 'history', 'provenance', 'graph', 'attempts', 'amendable') if d.get(k) not in (None, [], {})}


def generalize(ops):
    """A repair's operations without this scene's identities: what kind of operation on what kind of field."""
    out = []
    for op in ops:
        row = {}
        for k, v in op.items():
            if k in ('uid', 'target', 'target_uid', 'child', 'child_uid', 'parent', 'parent_uid', 'to', 'targets', 'objects', 'look_at', 'frame_objects'):
                row[k] = '<object>'
            elif k in ('op', 'action', 'type', 'path', 'kind', 'interpolation'):
                row[k] = v
            else:
                row[k] = '<value>'
        out.append(row)
    return out


def append_line(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + '\n')
        f.flush()
        os.fsync(f.fileno())


def fold_lessons(path):
    """{lesson_id: {pattern, fix, evidence[verified repairs], failed[…], scenes, trust}} from the lesson events.
    Trust: `candidate` after one verified repair; `verified` only when verified repairs come from at least two
    different scenes and outnumber the failures of the same pattern; `disputed` when they do not outnumber them."""
    out = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('schema') != LESSON_SCHEMA:
            continue
        l = out.setdefault(row['lesson_id'], {'lesson_id': row['lesson_id'], 'pattern': row['pattern'], 'fix': row.get('fix'), 'evidence': [], 'failed': [],
                                              'versions': row.get('versions'), 'conditions': []})
        if row['event'] == 'verified_repair':
            l['evidence'].append(row['evidence'])
            l['fix'] = row.get('fix') or l['fix']
            l['conditions'].append(row.get('conditions'))
        elif row['event'] == 'failed_repair':
            l['failed'].append(row['evidence'])
    for l in out.values():
        l['scenes'] = sorted({e['scene_lineage'] for e in l['evidence']})
        l['trust'] = ('disputed' if l['failed'] and len(l['failed']) >= len(l['evidence']) else
                      'verified' if len(l['scenes']) >= 2 else 'candidate')
    return out


# ---- submitting from outside the worker (the tool's side) -----------------------------------------------------------------
def submit(root, body):
    """Put a submission into a run's inbox; returns its number. Exclusive: two callers never share a number."""
    root = Path(root)
    inbox = root / 'inbox'
    inbox.mkdir(parents=True, exist_ok=True)
    for _ in range(50):
        have = [int(p.stem) for p in inbox.glob('[0-9]*.json')]
        state = read_json(root / 'run.json') or {}
        seq = max(have + [state.get('seq', {}).get('answered', 0)]) + 1
        path = inbox / f'{seq:06d}.json'
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, 'w') as f:
            json.dump({**body, 'at': now()}, f)
            f.flush()
            os.fsync(f.fileno())
        return seq
    raise LoopError('INBOX_BUSY', 'could not take a submission number')


def wait_answer(root, seq, timeout, alive=lambda: True, poll=0.25):
    """The worker's answer to submission `seq`, or None when the time is up or nobody is working on it any more."""
    path = Path(root) / 'answers' / f'{seq:06d}.json'
    end = time.time() + timeout
    while time.time() < end:
        got = read_json(path)
        if got is not None:
            return got
        if not alive():
            got = read_json(path)
            return got
        time.sleep(poll)
    return read_json(path)


# ---- as a mission: the steps of mission.py -----------------------------------------------------------------------------------
def mission_spec(blend, scene_spec=None, gate_spec=None, bounds=None, title=None, new=False, given=None, ids=None):
    """The mission of one scene's self-correction: open, one step per stage, the external verifier. new=True: the scene
    is built first (a step of its own between opening and the stages)."""
    args = {'blend': str(Path(blend).resolve()), **({'scene_spec': str(Path(scene_spec).resolve())} if scene_spec else {}),
            **({'gate_spec': str(Path(gate_spec).resolve())} if gate_spec else {}), **({'bounds': bounds} if bounds else {}), **({'new': True} if new else {}),
            **({'scene_spec_given': given} if given else {}), **({'ids': {k: v for k, v in ids.items() if k == 'session_id'}} if (ids or {}).get('session_id') else {})}
    tasks = [{'key': 'scene_open', 'subject': 'Open the scene and its specification', 'worker': 'scene.open', 'args': args, 'maxAttempts': 3}]
    last = 'scene_open'
    if new:
        tasks.append({'key': 'scene_build', 'subject': 'Build the scene: typed edits, each a step', 'worker': 'scene.stage', 'args': {'stage': 'build'}, 'deps': [last],
                      'maxAttempts': 6, 'timeout_s': float((bounds or {}).get('run_s', BOUNDS['run_s'])) + 600})
        last = 'scene_build'
    for name, _ in STAGES:
        key = f'stage_{name}'
        tasks.append({'key': key, 'subject': f'Stage {name}: gate, diagnose, repair, verify, commit', 'worker': 'scene.stage', 'args': {'stage': name},
                      'deps': [last], 'maxAttempts': 6, 'timeout_s': float((bounds or {}).get('run_s', BOUNDS['run_s'])) + 600})
        last = key
    tasks.append({'key': 'scene_final', 'subject': 'Verify the final scene from its file, outside the loop', 'worker': 'verify.scene', 'args': {}, 'deps': [last], 'maxAttempts': 3})
    return {'title': title or f'Scene self-correction: {Path(blend).name}', 'goal': 'every quality gate of the scene passes against its specification, verified from the saved file',
            'tasks': tasks}


def loop_of(step, cfg):
    def on_child(process):
        step.mission.child = process
    root = step.mission.dir / 'loop'
    lcfg = {**cfg, 'lessons': cfg.get('lessons') or str(Path(cfg.get('state_root') or step.mission.dir.parent) / 'scene-loop' / 'lessons.jsonl')}
    return Loop(root, lcfg, Backend(lcfg, root, on_child))


def w_scene_open(step, cfg):
    import mission
    import scene_spec as ss
    args = step.args
    root = step.mission.dir / 'loop'
    scene, gate = None, None
    if args.get('scene_spec'):
        scene = json.loads(Path(args['scene_spec']).read_text())
        verdict = ss.validate(scene)
        if not verdict['ok']:
            raise mission.StepError('INVALID_INPUT', 'the scene specification is not valid: ' + '; '.join(f'{e["path"]}: {e["message"]}' for e in verdict['errors'][:8]))
        gate = ss.to_gate_spec(scene)
    elif args.get('gate_spec'):
        gate = json.loads(Path(args['gate_spec']).read_text())
    else:
        raise mission.StepError('INVALID_INPUT', 'scene.open needs scene_spec or gate_spec')
    lcfg = {**cfg, 'lessons': cfg.get('lessons') or str(Path(cfg.get('state_root') or step.mission.dir.parent) / 'scene-loop' / 'lessons.jsonl')}

    def on_child(process):
        step.mission.child = process
    try:
        loop = Loop.create(root, args['blend'], gate, scene, lcfg, Backend(lcfg, root, on_child), args.get('bounds'), mission=step.mission.workflow, new=bool(args.get('new')),
                           ids=args.get('ids'))
        if args.get('scene_spec_given') and not loop.state['spec'].get('given'):
            loop.state['spec']['given'] = dict(args['scene_spec_given'])      # the caller's file: watched, never read again
            loop.save()
        loop.open_scene()
        ev = loop.ensure_head_eval()
    except LoopError as error:
        raise mission.StepError(error.code if error.code in mission.FINAL_CODES else 'WORKER_FAILED', str(error))
    head = loop.state['head']
    return {'outputs': [mission.output(head['blend'], 'scene_step'), mission.output(loop.state['spec']['gate_spec_file'], 'gate_spec')],
            'run': str(root), 'scene': loop.state['scene']['name'], 'scene_snapshot': head['snapshot'], 'spec': loop.state['spec'],
            'gates': loop.gate_rows(ev['id']), 'tool': {'name': 'blender', 'script': 'ops/scene_step.py', **loop.state['versions']}}


def w_scene_stage(step, cfg):
    import mission
    loop = loop_of(step, cfg)
    if loop.state is None:
        raise mission.StepError('DEPENDENCY_INVALID', 'the run this stage belongs to is gone')
    stage = step.args['stage']

    def should_stop():
        return step.mission.interrupted.is_set() or step.mission.stopping.is_set()
    try:
        status = loop.advance(until_stage=stage, should_stop=should_stop)
    except Stopped:
        raise mission.Interrupted(step.mission.interrupt_reason or 'the stage was stopped')
    except LoopError as error:
        raise mission.StepError(error.code if error.code in mission.FINAL_CODES else 'WORKER_FAILED', str(error))
    s = loop.state
    if stage == 'build':
        built = [r for r in loop.records('build') if r['body'].get('step')]
        return {'outputs': [mission.output(s['head']['blend'], 'scene_step')], 'stage': 'build', 'state': 'BUILT', 'quality': {'pass': True},
                'edits': s['build']['edits'], 'steps': len(built), 'objects': len((loop.eval_result(s['head']['eval']).get('names') or {})) if s['head'].get('eval') else None,
                'checkpoint': loop.checkpoint_of('build'), 'head': s['head']}
    state = next(x['state'] for x in status['stages'] if x['id'] == stage)
    nodes = {k: {x: n[x] for x in ('state', 'why', 'attempts', 'no_improvement')} for k, n in s['nodes'].items() if n['stage'] == stage}
    commit = s['stage_commits'].get(stage)
    return {'outputs': [mission.output(s['head']['blend'], 'scene_step')], 'stage': stage, 'state': state,
            'quality': {'pass': state == 'PASS', 'blocked': [k for k, n in nodes.items() if n['state'] in ('BLOCKED', 'ESCALATED')]},
            'nodes': nodes, 'checkpoint': (commit or {}).get('checkpoint') or loop.checkpoint_of(stage), 'head': s['head'],
            'attempts': [{'attempt': r['attempt'], 'verdict': r['body'].get('verdict'), 'reason': r['body'].get('reason'), 'node': r['node']}
                         for r in loop.records('verification') if r['stage'] == stage],
            'acceptance': loop.signals(s['head']['eval'])}


def w_verify_scene(step, cfg):
    """The external verifier on the final file: Blender opens it, gates.py measures it, nothing of the loop is trusted."""
    import mission
    loop = loop_of(step, cfg)
    if loop.state is None:
        raise mission.StepError('DEPENDENCY_INVALID', 'the run this check belongs to is gone')

    def should_stop():
        return step.mission.interrupted.is_set() or step.mission.stopping.is_set()
    try:
        status = loop.advance(should_stop=should_stop, wait=False)
    except Stopped:
        raise mission.Interrupted(step.mission.interrupt_reason or 'stopped')
    s = loop.state
    final = s['head']['blend']             # the loop's own copy: the folder file is output, never what is measured
    report = step.dir / 'verify_scene.json'
    script = Path(cfg['plugin']) / 'ops' / 'verify_scene.py'
    addon = Path(cfg.get('addon_parent') or Path(cfg['plugin']) / 'source' / 'blender' / 'addon') / 'opencode_blender_bridge'
    step.run([cfg.get('blender') or 'blender', '-b', final, '--factory-startup', '--python', script, '--', '--spec', s['spec']['gate_spec_file'], '--out', report,
              '--addon', addon], timeout=600, env=mission.cpu_env(), check=False)
    result = read_json(report) or {}
    ok = result.get('pass') is True
    blocked = [{'node': k, 'why': n['why'], 'attempts': n['attempts']} for k, n in s['nodes'].items() if n['state'] in ('BLOCKED', 'ESCALATED')]
    return {'outputs': [mission.output(final, 'scene_final'), mission.output(report, 'verify_report')] if report.exists() else [mission.output(final, 'scene_final')],
            'quality': {'pass': ok, 'failed': result.get('failed'), 'blame': None, 'needs_person': blocked or (None if ok else [{'node': 'verify', 'why': 'the external verifier does not pass'}]),
                        'gates': {g['gate']: g['pass'] for g in result.get('gates') or []}},
            'final': {'blend': final, 'sha256': sha256_file(final), 'scene_snapshot': result.get('scene_snapshot')}, 'status': status['status'], 'why': status.get('why')}


MISSION_WORKERS = {'scene.open': w_scene_open, 'scene.stage': w_scene_stage, 'verify.scene': w_verify_scene}


# ---- the command line: reading, and what only a person does ------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description='A scene self-correction run: read it, or lift a bound as a person.')
    ap.add_argument('op', choices=['status', 'records', 'reopen', 'release', 'lessons'])
    ap.add_argument('run_dir')
    ap.add_argument('node', nargs='?')
    ap.add_argument('--kind')
    ap.add_argument('--by')
    ap.add_argument('--reason')
    a = ap.parse_args()
    if a.op == 'lessons':
        print(json.dumps(list(fold_lessons(a.run_dir).values()), indent=1, ensure_ascii=False))
        return
    loop = Loop(a.run_dir)
    if loop.state is None:
        print(json.dumps({'error': {'code': 'NO_RUN', 'message': f'{a.run_dir} holds no run'}}))
        sys.exit(2)
    if a.op == 'status':
        print(json.dumps(loop.status(), indent=1, ensure_ascii=False))
    elif a.op == 'records':
        for row in loop.records(a.kind):
            print(json.dumps(row, ensure_ascii=False))
    elif a.op == 'release':
        # a person lets the scene of an ended run (BLOCKED, CANCELLED) be started afresh: the old run stays as it is
        if not a.by or not a.reason or not sys.stdin.isatty():
            print(json.dumps({'error': {'code': 'PERSON_ONLY', 'message': 'release RUN_DIR --by NAME --reason TEXT, typed by a person at a terminal'}}))
            sys.exit(2)
        loop.state['released'] = {'by': a.by, 'reason': a.reason, 'at': now()}
        loop.record('released', loop.state['released'])
        loop.save()
        print(json.dumps({'released': loop.state['run'], 'by': a.by}))
    else:
        if not a.node or not a.by or not a.reason or not sys.stdin.isatty():
            print(json.dumps({'error': {'code': 'PERSON_ONLY', 'message': 'reopen NODE --by NAME --reason TEXT, typed by a person at a terminal'}}))
            sys.exit(2)
        node = loop.state['nodes'].get(a.node)
        if not node:
            print(json.dumps({'error': {'code': 'NO_NODE', 'message': f'nodes: {sorted(loop.state["nodes"])}'}}))
            sys.exit(2)
        loop.record('reopened', {'node': a.node, 'by': a.by, 'reason': a.reason, 'was': {k: node[k] for k in ('state', 'why', 'attempts', 'no_improvement')}},
                    stage=node['stage'], node=a.node)
        node.update({'state': 'OPEN', 'why': None, 'attempts': 0, 'no_improvement': 0, 'signatures': [], 'refusals': 0, 'first_seen': time.time()})
        loop.state['budget']['deadline'] = time.time() + loop.state['bounds']['run_s']
        if loop.state['status'] == 'BLOCKED':
            loop.state['status'], loop.state['why'] = 'RUNNING', None
        loop.save()
        print(json.dumps({'reopened': a.node, 'by': a.by}))


if __name__ == '__main__':
    main()
