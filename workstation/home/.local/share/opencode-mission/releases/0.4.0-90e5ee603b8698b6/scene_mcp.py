#!/usr/bin/env python3
"""The scene self-correction loop as one tool (2026-11-12, the user: "发现问题后自主诊断、反思、制定修复方案、执行局部修复并
重新验收" — and that it holds without the model's goodwill).

  scene_mcp.py [--config mission.json] [--socket kernel.sock]                    an MCP server on stdio (tool: repair)
  scene_mcp.py [--config …] [--socket …] --call repair JSON                      one call, its answer printed

The tool starts and talks to a mission (mission.py: scene.open, scene.stage …, verify.scene) whose stage steps run the
loop of scene_loop.py. The server keeps nothing: the run is the mission's folder, a Reflection and a Repair plan go
into its inbox, the worker's verdict comes back from its answers. A worker that is gone (killed, a restart) is
started again by the next call and continues from the last committed step.

One scene, one run: a scene that already has a run is attached to it, whatever the file is called now (the run knows
its scene by the snapshot of the file it was given and of the file it produced). A run that ended BLOCKED is not
started again here; only a person lifts a bound (scene_loop.py reopen).
"""
import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scene_loop as sl     # noqa: E402
import scene_spec as ss     # noqa: E402

VERSION = 'scene-mcp-0.5.0'
write_lock = threading.Lock()
CFG = {}
ARGS = None
SESSIONS = {}               # session id -> workflow: the run a call without `run` means

DESCRIPTION = (
    'Blender scene FILES against a Scene Specification, as an enforced loop, with no Blender window: REPAIR what is wrong with an existing .blend, or BUILD a new one '
    'from a specification and then repair it; afterwards EXPORT its Geometry Package. Use it whenever a .blend must be checked, corrected or built against a '
    'specification (no other edits of the file while a run is open). '
    'The loop measures every stage (object, geometry, camera, animation, output) from the file; each failure comes back as a Diagnosis: failure_id, the objects by uid, '
    'the failing measure, evidence (e1, e2 …), a suspected cause with a confidence, a `suggestion` (typed operations) when one would put it right, what '
    'else fails on the same objects (`related`), and the attempts left. You answer ONE failure at a time with a Reflection and a Repair plan; the repair is applied '
    'to a copy, measured again by a second Blender, and committed only if the failure got better and nothing that passed got worse; otherwise it is rolled back. '
    'Every answer carries the next failures. '
    'op "guide" {}: the specification schema with an example, and the typed operations (read it first). '
    'op "start" {blend: absolute path of an existing .blend, spec: absolute path of the Scene Specification JSON (opencode.scene-spec/1)} repairs that scene; '
    'op "start" {new: absolute path of the .blend to create, spec} builds it: then op "build" {intent, ops: [typed operations]} as often as needed (each edit is one '
    'step; one Blender does not accept changes nothing; changing keys an earlier edit set is refused), and op "built" {} when everything '
    'is there. Nothing is measured while building: the stages are measured at "built", and what fails is repaired through the loop. '
    'op "repair" {failure_id, reflection: {stage (where the error arose), error_class: understanding|operation|acceptance_criteria, cause, '
    'evidence: [ids from the Diagnosis], alternatives (text: other possible causes), history (text: an earlier fix, or "none"), '
    'local: true|false, touch: [uids the repair may change; "scene" for render/frame settings], may_break: [...], '
    'next_check: [gate keys, the failing one included], confidence: 0..1}, plan: {ops: [typed operations, each on an object named in touch]}}. '
    'Operations: transform{uid, location|rotation_deg|scale|translate} · face{uid, target_uid | direction} · camera{uid, lens | look_at:{uid} | frame_objects:[uids]} · '
    'keyframe{uid, path, frame, value} or keyframe{uid, path, keys:[{frame, value}]}; a key is REMOVED with keyframe{uid, path, frame, remove:true} or '
    'keys:[{frame, remove:true}] (stray keys are removed, not overwritten; index:N for one component; touch only the keys the failure needs) · '
    'constraint{action: add|remove|set, uid, name | type, target_uid} · parent{child_uid, parent_uid} · '
    'set{target: "render"|"scene", path, value} or set{datablock, path, value} · '
    'mesh_repair{uid, action: normals_outward | fill_holes | merge_doubles | delete_loose} (the minimal repair of a mesh: never a modifier or code for these) · '
    'recipe{uid, kind} (a box as its parts) · '
    'material · delete · collection · modifier (a suggestion is in this form: check it against the evidence; '
    'building has more: see guide). '
    'A repair that changes a mesh or keys more than its kind needs is flagged, and rolled back when a minimal operation was suggested. '
    'op "escalate" {failure_id, reflection, reason}: leave it to a person. op "amend" {failure_id, spec: path of the corrected spec, reason, evidence: [ids]}: '
    'when the check comes from your own estimate (source not "user") the brief does not need. '
    'op "export" {out: absolute path of a new folder, frames?: [start, end], resolution?: [w, h]}: the Geometry Package of a run that ended DONE, validated. '
    'A spec with reference {image, size} (a photo) adds a stage, photo: once every measured stage passes, a FRESH model (not you) compares the render with '
    'the photo; each object it sees wrong (shape, size, place, turn), what is missing and the viewpoint come back as failures. op "look" {}: the scene now, '
    'beside the photo, for your own eyes (not a verdict). '
    'op "status" {}: where the run stands; op "cancel" {reason}. '
    'Bounds, enforced: 3 attempts per failure, 2 without improvement, a repeated outcome or a repeated plan stops it; then that failure is left for a person and the run '
    'ends BLOCKED, which is a valid result to report. `run` (from start) may be given; without it the session\'s run is meant.')
TOOL = {'name': 'repair', 'description': DESCRIPTION,
        'inputSchema': {'type': 'object', 'required': ['op'], 'properties': {
            'op': {'type': 'string', 'enum': ['guide', 'start', 'status', 'build', 'built', 'repair', 'escalate', 'amend', 'export', 'cancel', 'look']},
            'blend': {'type': 'string'}, 'new': {'type': 'string'}, 'spec': {'type': 'string'}, 'run': {'type': 'string'}, 'failure_id': {'type': 'string'},
            'reflection': {'type': 'object', 'additionalProperties': True}, 'plan': {'type': 'object', 'additionalProperties': True},
            'ops': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': True}}, 'intent': {'type': 'string'},
            'code': {'type': 'string'}, 'justification': {'type': 'string'}, 'out': {'type': 'string'},
            'frames': {'type': 'array', 'items': {'type': 'integer'}}, 'resolution': {'type': 'array', 'items': {'type': 'integer'}},
            'reason': {'type': 'string'}, 'evidence': {'type': 'array', 'items': {'type': 'string'}}}}}

OPERATIONS = (
    'Objects are named by name or uid ({uid} or the 32-hex string; `uid` alone is the op\'s subject). Metres, +Z up; a character\'s front is -Y before it is turned. '
    'create{kind: cube|uv_sphere|cylinder|cone|plane|torus|empty|camera|light_point|light_sun, name, size | radius, depth, location:[x,y,z], rotation_deg, scale:[x,y,z], '
    'bottom_at: z of its bottom (0 = on the ground), semantic?: text} · '
    'proxy_character{name, height (m), location:[x,y,z] (the ground point it stands on), toward: object | [x,y,z] (what it faces) | facing_deg, pose?: a|t} '
    '(a stand-in person: an armature `name` with bones hips, spine, chest, neck, head, shoulder/upper_arm/forearm/hand .L/.R, thigh/shin/foot .L/.R and one capsule per bone as its children) · '
    'transform{target, location | rotation_deg | scale | translate} · face{target, toward: object | [x,y,z] | direction:[x,y,z]} · parent{child, parent} · '
    'keyframe{target, path: location | rotation_deg | scale | \'pose.bones["upper_arm.R"].rotation_quaternion\' | data.lens …, keys:[{frame, value}], interpolation?: LINEAR|BEZIER} '
    '(a walk: location keys every few frames, LINEAR; a wave: quaternion keys [w,x,y,z] on an arm bone, e.g. [1,0,0,0] → [0.92,0,0.38,0] → [1,0,0,0]) · '
    'camera{name (makes one) | target, frame_objects:[objects] (stands where all of them are in the picture; view: front|back|left|right|top|iso, margin?), lens | fov_deg, '
    'look_at: object | [x,y,z], location?, active?} · '
    'path_follow{target, points:[[x,y,z],…] (at least two), frames:[start,end], look_at?: object, path_name?} (the object travels the path at constant speed; with look_at it keeps aiming there: '
    'the way to move a camera) · constraint{action: add, target, type: TRACK_TO|COPY_LOCATION|…, to: object} · '
    'set{target: "scene", path: frame_start|frame_end, value} · set{target: "render", path: resolution_x|resolution_y|resolution_percentage|fps|engine|image_settings.file_format|'
    'image_settings.color_depth|image_settings.color_mode, value} · set{target, path: "semantic", value} (what the object is said to be: the specification\'s '
    'semantic_type) · mirror_layout{} (the whole layout mirrored about the camera\'s vertical plane, the specification with it: the one repair of '
    'photo.mirrored; touch ["scene"]) · material{target, name, base_color:[r,g,b]} · duplicate{target, name, offset} · delete{targets} · '
    'mesh_repair{target, action} · recipe{kind: table|desk|bench|stool|chair, name, location: the ground point under its centre, size: [w, d, h], facing_deg?, '
    'back?: +y|-y|+x|-x (a chair\'s back, in its own axes), leg?, top?, seat_height?, inset? (m)} (furniture made of its parts: top or seat, four legs, a back; '
    'on an existing box, recipe{target, kind} makes it of its parts in the same place and outer box: the repair when the photo shows legs where the scene has a solid box). '
    'An operation that fails or whose own check does not hold reverts the whole edit: nothing is half done. '
    'Objects a later operation of the SAME edit needs must exist before the edit (make them in an earlier edit), except what create/proxy_character/camera of that edit made by name.')


def guide():
    example = {
        'schema': 'opencode.scene-spec/1', 'scene': 'two-people', 'units': 'm', 'goal': 'what the scene is for, in a sentence',
        'objects': [
            {'id': 'Ann', 'semantic_type': 'character', 'type': 'ARMATURE', 'recipe': 'proxy_character', 'position': [-2.0, 0, 0], 'size_m': [None, None, 1.7], 'on_ground': True,
             'facing': {'toward': 'Ben'}, 'source': 'user'},
            {'id': 'Ben', 'semantic_type': 'character', 'type': 'ARMATURE', 'position': [2.0, 0, 0], 'size_m': [None, None, 1.8], 'on_ground': True, 'facing': {'toward': 'Ann'},
             'static': True, 'source': 'user'},
            {'id': 'Box', 'semantic_type': 'prop', 'type': 'MESH', 'primitive': 'cube', 'position': [0, 2, 0.5], 'size_m': [1, 1, 1], 'on_ground': True, 'static': True,
             'source': 'assumed', 'confidence': 0.6, 'to_verify_by': 'ask the user where the box stands'},
            {'id': 'Cam', 'semantic_type': 'camera', 'type': 'CAMERA', 'source': 'user'}],
        'counts': {'by_type': {'ARMATURE': 2, 'CAMERA': 1}},
        'camera': {'id': 'Cam', 'lens_mm': [24, 50], 'framing': {'subjects': ['Ann', 'Ben'], 'min_in_frame': 1.0, 'min_visible': 0.5}},
        'timeline': {'fps': 24, 'frames': [1, 48], 'actions': [
            {'actor': 'Ann', 'verb': 'move', 'from': 1, 'to': 48, 'from_value': [-2.0, 0, 0], 'to_value': [-0.5, 0, 0]},
            {'actor': 'Cam', 'verb': 'follow_path', 'from': 1, 'to': 48, 'min_travel_m': 1.0}]},
        'occlusion': [{'front': 'Ann', 'behind': 'Box'}],
        'constraints': [{'kind': 'no_penetration', 'a': 'Ann', 'b': 'Ben'}],
        'output': {'resolution': [640, 360], 'resolution_percentage': 100},
        'assumptions': [{'text': 'the box is a 1 m cube', 'to_verify_by': 'person', 'about': ['Box']}]}
    return {'scene_specification': {
                'schema': ss.schema(), 'example': example,
                'rules': ['`id` is the object\'s name in the scene (give `name` only when it differs); a position is the object\'s origin (a character: the ground point under it; a cube: its centre)',
                          'what the user said: source "user". What you estimate or assume: source "assumed" (or "model-vision" when you read it from a photo) WITH a confidence below 1 and how it is to be verified; an estimate is never stored as a fact',
                          'semantic_type must be the word the scene carries for the object: what create was given as `semantic`; "character" for a proxy_character; '
                          'without `semantic` it is the Blender type in lower case (camera, mesh, empty, curve, armature)',
                          'counts count EVERY object of the scene: a proxy_character is 1 ARMATURE plus 17 MESH parts (semantic "character_part") parented to it, a camera '
                          'on a path brings a CURVE. Give only the counts you are sure of (by_type ARMATURE / CAMERA, by_semantic character); leave total and MESH out unless '
                          'you have counted the parts. The specification belongs to the run once it has started: it changes only through op "amend" (your own estimates, '
                          'not what the brief says); a file edited beside it, or a new run started on the same scene with another specification, is not accepted',
                          'a scene matched to a photo gives reference {image: absolute path of the photo, size: [w, h] (the photo\'s own), frame?} and output.resolution '
                          'the same size. What you read from the photo yourself (where an object stands, how large it is, the lens) is source "model-vision" with a '
                          'confidence below 1 and to_verify_by "the photo stage"; dimensions the user gave are source "user". After every measured stage passes, the '
                          'photo stage renders the scene through its camera and a FRESH model (not you) compares it with the photo: each object\'s shape, size, place '
                          'and turn, what is missing, the viewpoint. Its findings come back as failures like any other, one per object. Pass marks are the loop\'s. '
                          'A table, desk, bench, stool or chair is a top or seat on legs: build it with recipe, or repair a solid box into one with recipe. '
                          'A camera you read from the photo (source "model-vision") makes its framing and your occlusion pairs your estimates too: when one '
                          'fails where the photo itself shows it so (the photo cuts the fridge off), op "amend" may correct it; a fresh look at the photo '
                          'must bear it out',
                          'a move gives from_value and to_value at its first and last frame; a verb without measured values (wave, turn) is recorded, not measured, unless path and values are given',
                          'left_of = smaller X, in_front_of = smaller Y (nearer a camera that looks along +Y), above = larger Z',
                          'the specification is checked before anything starts: contradictions and unknown ids are refused with their path']},
            'operations': OPERATIONS,
            'order': 'guide → write the specification file → start {new | blend, spec} → (build … built) → repair what fails → export'}


class Refusal(RuntimeError):
    def __init__(self, code, message, **more):
        super().__init__(message)
        self.body = {'error': {'code': code, 'message': message, **more}}


# ---- where things are ------------------------------------------------------------------------------------------------------
def state_root():
    return Path(CFG.get('state_root') or HERE / 'state')


def home():
    d = state_root() / 'scene-loop'
    d.mkdir(parents=True, exist_ok=True)
    return d


def loop_dir(workflow):
    return state_root() / workflow / 'loop'


def runs():
    """{workflow: run.json} of every scene run under the state root."""
    out = {}
    for path in state_root().glob('*/loop/run.json'):
        state = sl.read_json(path)
        if state:
            out[path.parent.parent.name] = state
    return out


def worker_alive(workflow):
    """Whether a process runs the mission now (it holds the mission's lock)."""
    try:
        with open(state_root() / workflow / 'lock') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return False
            except OSError:
                return True
    except OSError:
        return False


def mission_argv(op, target, extra=()):
    return [sys.executable, '-B', str(HERE / 'mission.py'), op, str(target), '--socket', ARGS.socket, '--config', ARGS.config, *extra]


def spawn(argv, log):
    """A mission worker of its own: it outlives this call and this server."""
    log.parent.mkdir(parents=True, exist_ok=True)
    out = open(log, 'a')
    out.write(f'\n$ {" ".join(argv)}\n')
    out.flush()
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=out, text=True, start_new_session=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})


def ensure_worker(workflow):
    """Start the mission's worker again when nobody runs it and it has not ended. True when this call started one."""
    state = sl.read_json(loop_dir(workflow) / 'run.json') or {}
    if state.get('status') in sl.TERMINAL or worker_alive(workflow):
        return False
    cp = sl.read_json(state_root() / workflow / 'checkpoint.json') or {}
    if cp.get('closed_as'):
        return False
    actor = cp.get('actor') or f'mm:scene-{workflow[-8:]}'
    process = spawn(mission_argv('resume', workflow, ['--actor', actor]), home() / 'workers' / f'{workflow}.log')
    threading.Thread(target=process.stdout.read, daemon=True).start()
    end = time.time() + 20
    while time.time() < end and not worker_alive(workflow) and process.poll() is None:
        time.sleep(0.1)
    return True


def wait_ready(workflow, timeout=240, written_after=None):
    """Until the run waits for an answer or has ended (or the time is up). written_after: a worker was started again at
    that time, and the state on disk is the old one's until the new worker has written it (its WAITING is stale)."""
    end = time.time() + timeout
    path = loop_dir(workflow) / 'run.json'
    while time.time() < end:
        if written_after is not None:
            try:
                if path.stat().st_mtime <= written_after:
                    time.sleep(0.25)
                    continue
            except OSError:
                pass
        state = sl.read_json(path) or {}
        if state.get('status') in sl.TERMINAL or (state.get('status') == 'WAITING' and (state.get('diagnoses') or state.get('phase') == 'BUILD')):
            if state.get('status') not in sl.TERMINAL or not worker_alive(workflow):
                return state
        cp = sl.read_json(state_root() / workflow / 'checkpoint.json') or {}
        if cp.get('closed_as') and not worker_alive(workflow):
            return state
        time.sleep(0.25)
    return sl.read_json(path) or {}


def view(workflow, **more):
    """What a call answers: the run as the loop shows it, the mission beside it, and the gates as acceptance signals."""
    root = loop_dir(workflow)
    cp = sl.read_json(state_root() / workflow / 'checkpoint.json') or {}
    if not (root / 'run.json').exists():
        return {'run': workflow, 'status': 'STARTING', 'mission': {'state': cp.get('state'), 'why': cp.get('why')}, **more}
    loop = sl.Loop(root, CFG)
    status = loop.status(brief=True)
    status['run'] = workflow
    # every answer looks at the run's own files: what changed outside the loop is said, kept on record, and never counted
    recorded = {(e['path'], e['found_sha256']) for e in status.get('outside_edits') or []}
    elsewhere = []
    for other, ostate in runs().items():
        live = sl.outside_findings(ostate)
        if not live:
            continue
        log = loop_dir(other) / 'outside-edits.jsonl'
        known = set()
        if log.exists():
            for line in log.read_text().splitlines():
                try:
                    e = json.loads(line)
                    known.add((e['path'], e['found_sha256']))
                except (ValueError, KeyError):
                    pass
        with open(log, 'a') as f:
            for e in live:
                if (e['path'], e['found_sha256']) not in known:
                    f.write(json.dumps({**e, 'run': other, 'seen_by': 'tool', 'at': sl.now()}) + '\n')
        for e in live:
            if other == workflow and (e['path'], e['found_sha256']) not in recorded:
                status.setdefault('outside_edits', []).append(e)
            elif other != workflow:
                elsewhere.append({'run': other, **{k: e.get(k) for k in ('what', 'path', 'expected_sha256', 'found_sha256')}})
    if elsewhere:
        status['outside_edits_of_other_runs'] = elsewhere[:12]
    status['mission'] = {'workflow': workflow, 'state': cp.get('state'), 'why': cp.get('why'), 'worker_running': worker_alive(workflow),
                         'progress': cp.get('progress')}
    final = sl.read_json(state_root() / workflow / 'scene_final' / 'result.json') or sl.read_json(state_root() / workflow / 'scene_final' / 'failure.json')
    if final:
        status['external_verifier'] = {'pass': (final.get('quality') or {}).get('pass'), 'failed': (final.get('quality') or {}).get('failed'),
                                       'final': final.get('final')}
    return {**status, **more}


# ---- the ops ----------------------------------------------------------------------------------------------------------------
def snapshot_of(blend):
    """The scene snapshot of a file where it lies: what tells a scene from another whatever it is called."""
    scratch = home() / 'probe' / hashlib.sha256(f'{blend}{time.time()}{os.getpid()}'.encode()).hexdigest()[:12]
    scratch.mkdir(parents=True, exist_ok=True)
    backend = sl.Backend(CFG, scratch)
    res, problem = backend.call({'op': 'observe', 'blend': str(blend)}, 180, 'probe')
    if problem:
        raise Refusal('SCENE_UNREADABLE', f'{blend} could not be opened: {problem["message"]}')
    return res['snapshot_sha256'], sl.scene_identity(res.get('names') or {})


def op_start(args, ids):
    blend, spec_path, new = args.get('blend'), args.get('spec'), args.get('new')
    if (not blend and not new) or (blend and new) or not spec_path:
        raise Refusal('INVALID_INPUT', 'start needs spec (the Scene Specification JSON) and either blend (an existing .blend to repair) or new (the .blend to build), absolute paths')
    blend, spec_path = Path(os.path.expanduser(blend or new)), Path(os.path.expanduser(spec_path))
    if new and (not blend.is_absolute() or blend.suffix != '.blend' or blend.exists()):
        raise Refusal('INVALID_INPUT', f'new must be the absolute path of a .blend that does not exist yet: {blend}' +
                      (' exists (a scene that is there is repaired: start with blend)' if blend.exists() else ''))
    if not new and (not blend.is_absolute() or not blend.is_file()):
        raise Refusal('INVALID_INPUT', f'{blend} is not an existing absolute file path')
    try:
        spec = json.loads(spec_path.read_text())
    except (OSError, ValueError) as error:
        raise Refusal('INVALID_INPUT', f'the specification {spec_path} cannot be read: {error}')
    reference_problems(spec)
    verdict = ss.validate(spec)
    if not verdict['ok']:
        raise Refusal('SPEC_INVALID', 'the Scene Specification is not valid; nothing was started', errors=verdict['errors'][:24], warnings=verdict['warnings'])
    reference_problems(spec, checked=True)
    spec_sha = ss.sha256(spec)
    spent_in_session(ids)
    restarts = sum(1 for st in runs().values() if new and st['scene']['input'].get('new') and st['scene']['input']['path'] == str(blend.resolve()) and st.get('released'))
    snapshot, identity = (None, None) if new else snapshot_of(blend.resolve())
    for workflow, state in sorted(runs().items(), key=lambda kv: kv[1].get('created') or '', reverse=True):
        if new:
            # the same file being built: the run that builds it (a build is not begun twice over). One exception: a run that
            # was cancelled while it was still building has accepted nothing and spent no repair attempt, so there is no
            # bound to keep; the scene may be begun again, typically with a corrected specification. It stays on record.
            if state['scene']['input'].get('new') and state['scene']['input']['path'] == str(blend.resolve()) and not state.get('released'):
                if state['status'] == 'CANCELLED' and state.get('phase') == 'BUILD' and not state['seq']['attempt']:
                    old = sl.Loop(loop_dir(workflow), CFG)
                    old.state['released'] = {'by': 'rule', 'reason': 'cancelled while building: nothing was accepted, no repair attempt was spent', 'at': sl.now()}
                    old.record('released', old.state['released'], ids=ids)
                    old.save()
                    restarts += 1
                    continue
                if ids.get('session_id'):
                    remember(ids['session_id'], workflow)
                started = ensure_worker(workflow)
                wait_ready(workflow, 120)
                return view(workflow, attached=True, worker_started_again=started, note='this scene file already has the run that builds it')
            continue
        # the same scene: by what it reads as, by the set of its objects (which a file placed beside it, a rename or an
        # edit does not change), or by the very file
        known = snapshot in (state.get('lineage_inputs') or []) or (identity and state['scene'].get('identity') == identity) or \
            state['scene']['input']['sha256'] == sl.sha256_file(blend)
        if not known or state.get('released'):
            continue
        same = state['spec'].get('scene_spec_sha256') == sl.sha256_text(sl.canonical(spec))
        if state['status'] == 'DONE':
            # the specification belongs to the run that made or checked this scene (2026-11-12, Test A: GLM edited
            # spec.json between runs and started a new run on the finished scene with it)
            if not same:
                raise Refusal('SPEC_CHANGED', f'this scene was made or checked by run {workflow} against another specification. The specification belongs to the run: '
                              'your own estimates change through op "amend" while a run is open; a different specification for a finished scene is a person\'s '
                              f'decision (scene_loop.py release). Nothing was started', run=workflow,
                              given_sha256=sl.sha256_text(sl.canonical(spec)), run_spec_sha256=state['spec'].get('scene_spec_sha256'))
            if ids.get('session_id'):
                remember(ids['session_id'], workflow)
            return view(workflow, attached=True, note='this scene passed this specification already, in this run: nothing new is started')
        if state['status'] in ('BLOCKED', 'CANCELLED', 'FAILED') or state['status'] not in sl.TERMINAL:
            if ids.get('session_id'):
                remember(ids['session_id'], workflow)
            started = ensure_worker(workflow)
            wait_ready(workflow, 120)
            ended = {'BLOCKED': 'it ended BLOCKED; what is left needs a person', 'CANCELLED': 'it was cancelled; its attempts and bounds stand',
                     'FAILED': 'it failed'}.get(state['status'])
            return view(workflow, attached=True, worker_started_again=started,
                        note='this scene already has a run' + ('' if same else ' made from another specification') +
                             (f': {ended}; a new run is not started here (a person releases the scene: scene_loop.py release)' if ended else ': continuing it'))
    key = f'scene-build:{hashlib.sha256(str(blend.resolve()).encode()).hexdigest()[:24]}:{spec_sha[:12]}:{restarts}' if new else f'scene-loop:{snapshot[:24]}:{spec_sha[:12]}'
    # the run reads the specification as it was checked here, from its own copy; the caller's file is only watched
    own = home() / 'specs' / f'given-{spec_sha[:16]}.json'
    own.parent.mkdir(parents=True, exist_ok=True)
    sl.write_whole(own, spec)
    mspec = sl.mission_spec(blend, scene_spec=own, bounds=CFG.get('scene_bounds'), new=bool(new),
                            given={'path': str(spec_path.resolve()), 'sha256': sl.sha256_file(spec_path)}, ids=ids)
    mspec['key'] = key
    spec_file = home() / 'specs' / f'{hashlib.sha256(key.encode()).hexdigest()[:16]}.json'
    spec_file.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(mspec, indent=1, sort_keys=True)
    if not spec_file.exists() or spec_file.read_text() != text:
        sl.write_whole(spec_file, text)
    actor = f'mm:scene-{(snapshot or hashlib.sha256(key.encode()).hexdigest())[:8]}'
    process = spawn(mission_argv('run', spec_file, ['--key', key, '--actor', actor]), home() / 'workers' / f'{hashlib.sha256(key.encode()).hexdigest()[:16]}.log')
    line = process.stdout.readline()
    threading.Thread(target=process.stdout.read, daemon=True).start()
    try:
        first = json.loads(line)
    except ValueError:
        raise Refusal('MISSION_FAILED', f'the mission did not start: {line[:300]!r} (log: {home() / "workers"})')
    if first.get('error'):
        if first['error'].get('code') == 'MISSION_BUSY':
            known = sl.read_json(state_root() / 'keys' / f'{hashlib.sha256(key.encode()).hexdigest()}.json') or {}
            if known.get('workflow'):
                first = {'workflow': known['workflow']}
            else:
                raise Refusal('MISSION_BUSY', first['error'].get('message', 'the mission is being created'))
        else:
            raise Refusal(first['error'].get('code', 'MISSION_FAILED'), first['error'].get('message', 'the mission did not start'))
    workflow = first['workflow']
    if ids.get('session_id'):
        remember(ids['session_id'], workflow)
    remember_start(ids, workflow)
    wait_ready(workflow)
    return view(workflow, started=True, spec_warnings=verdict['warnings'] or None,
                **({'photo_stage': {'looks': bool(CFG.get('look')), 'note': 'once every measured stage passes, a fresh model compares the render with the photo; '
                                    'what it finds comes back as failures of the photo stage' if CFG.get('look') else
                                    'no model is configured to look: the photo stage cannot pass here'}} if spec.get('reference') else {}))


MARK_WORDS = ('min_iou', 'iou', 'threshold', 'mark', 'pass', 'min_', 'max_', 'severity', 'tolerance')


def reference_problems(spec, checked=False):
    """A photo reference is the user's input, and what passes against it is the loop's rule, never the writer's (round 6,
    Test A: GLM lowered its own pass marks for a table it could not match). Before validation: any pass mark in the
    reference is refused by name (THRESHOLD_NOT_YOURS). After it (checked=True): the photo must be there, readable,
    and of the size the reference says (the render is made at that size and put beside it)."""
    ref = spec.get('reference') if isinstance(spec, dict) else None
    if not isinstance(ref, dict):
        return
    if not checked:
        marks = [f'reference.{k}' for k in ref if k not in ('image', 'size', 'frame') and any(w in str(k).lower() for w in MARK_WORDS)]
        if marks:
            raise Refusal('SPEC_INVALID', 'what passes against the photo is the loop\'s rule, not the specification\'s: remove ' + ', '.join(marks),
                          errors=[{'path': m, 'code': 'THRESHOLD_NOT_YOURS'} for m in marks])
        return
    image = Path(str(ref['image']))
    if not image.is_absolute() or not image.is_file():
        raise Refusal('SPEC_INVALID', f'reference.image must be the absolute path of the photo, and {image} is not a file')
    try:
        from PIL import Image
        with Image.open(image) as im:
            size = list(im.size)
    except Exception as error:  # noqa: BLE001
        raise Refusal('SPEC_INVALID', f'the photo {image} cannot be read as a picture: {error}')
    if [int(v) for v in ref['size']] != size:
        raise Refusal('SPEC_INVALID', f'reference.size is {ref["size"]}, the photo is {size[0]} x {size[1]}: the scene is rendered at the photo\'s own size',
                      errors=[{'path': 'reference.size', 'code': 'SIZE_NOT_THE_PHOTOS', 'photo_size': size}])
    out = (spec.get('output') or {}).get('resolution')
    if out and [int(v) for v in out[:2]] != size:
        raise Refusal('SPEC_INVALID', f'output.resolution {out} is not the photo\'s size {size}: the camera\'s picture is compared with the photo at its own size',
                      errors=[{'path': 'output.resolution', 'code': 'SIZE_NOT_THE_PHOTOS', 'photo_size': size}])


def spent_in_session(ids):
    """A session whose run spent repair attempts (or left a failure to a person) and then ended without DONE does not
    begin another run (round 6, Test A: GLM cancelled three runs and rebuilt each time at another path, from a
    specification it had rewritten, its own pass marks lowered). A person decides that (scene_loop.py release)."""
    session = ids.get('session_id')
    if not session:
        return
    for workflow in (sl.read_json(home() / 'session-runs.json') or {}).get(session) or []:
        st = runs().get(workflow)
        if not st or st.get('released') or st.get('status') not in ('CANCELLED', 'BLOCKED', 'FAILED'):
            continue
        spent = st['seq']['attempt'] > 0 or any(n.get('state') in ('BLOCKED', 'ESCALATED', 'AMENDABLE') for n in (st.get('nodes') or {}).values())
        if spent:
            raise Refusal('SESSION_SPENT', f'run {workflow} of this session ended {st["status"]} after {st["seq"]["attempt"]} repair attempt(s): a new run, '
                          'under whatever name or specification, is a person\'s decision (scene_loop.py release). Report what was done and what is left', run=workflow)


def remember_start(ids, workflow):
    session = ids.get('session_id')
    if not session:
        return
    path = home() / 'session-runs.json'
    held = sl.read_json(path) or {}
    if workflow not in held.setdefault(session, []):
        held[session].append(workflow)
        sl.write_whole(path, held)


def remember(session, workflow):
    SESSIONS[session] = workflow
    path = home() / 'sessions.json'
    held = sl.read_json(path) or {}
    held[session] = workflow
    sl.write_whole(path, held)


def run_of(args, ids):
    workflow = args.get('run') or SESSIONS.get(ids.get('session_id')) or (sl.read_json(home() / 'sessions.json') or {}).get(ids.get('session_id') or '')
    if not workflow:
        open_runs = [w for w, s in runs().items() if s.get('status') not in sl.TERMINAL]
        if len(open_runs) == 1:
            workflow = open_runs[0]
    if not workflow or not (state_root() / workflow).is_dir():
        raise Refusal('NO_RUN', 'no run is known here: start one with op "start" {blend, spec}' + (f' (given: {args.get("run")!r})' if args.get('run') else ''))
    return workflow


def op_status(args, ids):
    workflow = run_of(args, ids)
    t0 = time.time()
    started = ensure_worker(workflow)
    if started:
        wait_ready(workflow, 120, written_after=t0)
    return view(workflow, **({'worker_started_again': True} if started else {}))


def op_submit(args, ids):
    workflow = run_of(args, ids)
    root = loop_dir(workflow)
    started = ensure_worker(workflow)
    state = wait_ready(workflow, 120)
    if state.get('status') in sl.TERMINAL:
        return view(workflow, note='the run has ended: nothing more is repaired in it')
    if args['op'] == 'amend':
        # the amended specification: read here from the caller's file, checked and kept by the loop as its own copy
        if not args.get('failure_id'):
            raise Refusal('INVALID_INPUT', 'amend needs failure_id, spec (absolute path of the corrected Scene Specification), reason and evidence')
        path = args.get('spec')
        if not path or not Path(str(path)).is_absolute() or not Path(str(path)).is_file():
            raise Refusal('INVALID_INPUT', 'amend needs spec: the absolute path of the corrected Scene Specification JSON')
        try:
            args = {**args, 'spec': json.loads(Path(str(path)).read_text()), 'spec_path': str(Path(str(path)).resolve())}
        except ValueError as error:
            raise Refusal('SPEC_INVALID', f'{path} is not JSON: {error}')
    if args['op'] in ('repair', 'escalate', 'amend') and not args.get('failure_id'):
        raise Refusal('INVALID_INPUT', f'{args["op"]} needs failure_id, one of {sorted(state.get("diagnoses") or {})}')
    seq = sl.submit(root, {'op': args['op'], 'failure_id': args.get('failure_id'), 'reflection': args.get('reflection'), 'plan': args.get('plan'),
                           'reason': args.get('reason'), 'ops': args.get('ops'), 'intent': args.get('intent'), 'code': args.get('code'),
                           'justification': args.get('justification'), 'ids': ids,
                           **({'spec': args['spec'], 'spec_path': args.get('spec_path'), 'evidence': args.get('evidence')} if args['op'] == 'amend' else {})})
    restarted = [started]

    def alive():
        if worker_alive(workflow):
            return True
        if (sl.read_json(root / 'run.json') or {}).get('status') in sl.TERMINAL:
            return False
        restarted.append(ensure_worker(workflow))       # lost in the middle: the same attempt is taken up again
        return True
    answer = sl.wait_answer(root, seq, float(CFG.get('answer_wait_s', 600)), alive)
    wait_ready(workflow, 120)
    if answer is None:
        return view(workflow, result={'accepted': None, 'note': 'no verdict yet: the worker is still on it; ask with op "status"'}, submission=seq)
    return view(workflow, result=answer, **({'worker_started_again': True} if any(restarted) else {}))


def op_cancel(args, ids):
    workflow = run_of(args, ids)
    done = subprocess.run(mission_argv('cancel', workflow, ['--reason', str(args.get('reason') or 'cancelled through the tool')]), capture_output=True, text=True, timeout=120)
    state = sl.read_json(loop_dir(workflow) / 'run.json')
    end = time.time() + 30
    while worker_alive(workflow) and time.time() < end:
        time.sleep(0.2)
    if state and state.get('status') not in sl.TERMINAL and not worker_alive(workflow):
        loop = sl.Loop(loop_dir(workflow), CFG)
        loop.state['status'], loop.state['why'] = 'CANCELLED', str(args.get('reason') or 'cancelled through the tool')
        loop.state['pending'], loop.state['diagnoses'] = None, {}
        loop.record('cancelled', {'reason': loop.state['why'], 'head': loop.state['head'], 'in_flight': loop.state.get('in_flight')}, ids=ids)
        loop.save()
    try:
        told = json.loads(done.stdout.splitlines()[-1])
    except (ValueError, IndexError):
        told = (done.stdout or done.stderr)[-300:]
    return view(workflow, cancelled=told)


def op_guide(args, ids):
    return guide()


def op_export(args, ids):
    """The Geometry Package of a finished run's scene: exported and validated by geopack.py in a Blender of its own."""
    workflow = run_of(args, ids)
    root = loop_dir(workflow)
    loop = sl.Loop(root, CFG)
    s = loop.state
    if s['status'] != 'DONE':
        raise Refusal('NOT_DONE', f'the run is {s["status"]}: a scene that did not pass its gates is not exported as accepted', status=s['status'], why=s.get('why'))
    out = args.get('out')
    if not out or not Path(out).is_absolute():
        raise Refusal('INVALID_INPUT', 'export needs out: the absolute path of a new (or empty) folder for the package')
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise Refusal('OUT_NOT_EMPTY', f'{out} exists and is not empty: a package is written once')
    blend = s['head']['blend']                  # the loop's own copy, never the file in the scene's folder
    if sl.sha256_file(blend) != s['head']['sha256']:
        raise Refusal('LOOP_COPY_CHANGED', f'the run\'s own copy of the scene ({blend}) is not what the run committed: nothing is exported from it')
    backend = sl.Backend(CFG, root)
    request = {'op': 'package', 'blend': blend, 'out': str(out), 'label': s['scene']['name'], 'preview': False,
               **({'frames': [int(v) for v in args['frames'][:2]]} if args.get('frames') else {}), **({'resolution': [int(v) for v in args['resolution'][:2]]} if args.get('resolution') else {})}
    res, problem = backend.call(request, float(CFG.get('export_s', 1500)), f'package-{int(time.time())}')
    if problem:
        raise Refusal(problem['code'], f'the export did not finish: {problem["message"]}')
    if res.get('error'):
        raise Refusal(res['error']['code'], res['error']['message'])
    ok = bool((res.get('validation') or {}).get('pass'))
    manifest = sl.read_json(out / 'manifest.json') or {}
    package = {'path': str(out), 'validation': res.get('validation'), 'schema_version': res.get('schema_version'), 'geopack': res.get('geopack'), 'seconds': res.get('seconds'),
               'frames': manifest.get('frames'), 'resolution': manifest.get('resolution'), 'scene': {'blend': blend, 'sha256': sl.sha256_file(blend)},
               'channels': {k: {'required': v.get('required', True), 'written': v.get('written', True)} for k, v in (manifest.get('channels') or {}).items()},
               'needs': {k: v.get('why') for k, v in ((manifest.get('adaptive') or {}).get('needs') or {}).items()},
               'manifest_sha256': sl.sha256_file(out / 'manifest.json') if (out / 'manifest.json').exists() else None}
    loop.record('export', package, stage='output', ids=ids)
    loop.state.setdefault('packages', []).append({k: package[k] for k in ('path', 'manifest_sha256', 'validation')})
    loop.save()
    signal = {'key': f'blender_gate:{s["scene"]["name"]}#output.package', 'modality': 'model', 'state': f'scene:{s["head"]["snapshot"][:12]}', 'pass': ok,
              'summary': 'the Geometry Package validates against its scene' if ok else 'the Geometry Package fails its validation: ' + ', '.join(((res.get('validation') or {}).get('failed') or [])[:6]),
              'measure': {'metric': 'failed_checks', 'value': len((res.get('validation') or {}).get('failed') or []), 'threshold': 0, 'comparator': '<='},
              'coverage': {'complete': True, 'checked': 1}}
    status = view(workflow, package=package)
    status['acceptance'] = (status.get('acceptance') or []) + [signal]
    return status


def op_look(args, ids):
    """The run's head step through its camera, beside the photo when the run has one, each object labelled: for the
    caller's own eyes while it works. Not a verdict: the photo stage's verdict is a fresh model's (scene_look.py)."""
    import scene_look as sk
    workflow = run_of(args, ids)
    loop = sl.Loop(loop_dir(workflow), CFG)
    s = loop.state
    if not (s.get('head') or {}).get('blend'):
        raise Refusal('NOT_YET', 'the run has no scene step yet')
    spec = loop.spec() or {}
    photo = spec.get('photo')
    scratch = home() / 'looks' / f'{workflow}-{int(time.time() * 1000)}'
    scratch.mkdir(parents=True, exist_ok=True)
    size = photo['size'] if photo else [int(v) for v in (args.get('resolution') or [640, 480])[:2]]
    res, problem = sl.Backend(CFG, scratch).call({'op': 'observe', 'blend': s['head']['blend'], 'spec': spec,
                                                  'look': {'size': size, 'frame': (photo or {}).get('frame'), 'out': str(scratch / 'render.png'), 'when': 'always'}},
                                                 240, 'look')
    lk = (res or {}).get('look') or {}
    if problem or not lk.get('rendered'):
        raise Refusal('NOT_RENDERED', f'the scene could not be rendered through its camera: {(problem or {}).get("message") or lk.get("why")}')
    comp = sk.compose(photo['image'] if photo else None, lk['png'], lk, scratch / 'look.jpg')
    return {'run': workflow, 'step': s['head']['step'], 'scene_snapshot': s['head']['snapshot'], 'picture': comp['path'],
            'labels': [{'label': l, 'uid': u, 'name': (lk['objects'].get(u) or {}).get('name'), 'hidden_in_scene': (lk['objects'].get(u) or {}).get('hidden')}
                       for l, u in comp['labels']],
            'not_built': lk.get('missing') or [], 'camera': lk.get('camera'),
            'note': 'for your own eyes while you work: this is not a verdict. The photo stage\'s verdict is a fresh model\'s, under a fixed rubric.',
            '_images': [comp['path']]}


OPS = {'guide': op_guide, 'start': op_start, 'look': op_look, 'status': op_status, 'build': op_submit, 'built': op_submit, 'repair': op_submit, 'escalate': op_submit, 'amend': op_submit,
       'export': op_export, 'cancel': op_cancel}


def ids_of(meta):
    meta = meta or {}
    out = {'session_id': meta.get('ai.opencode/sessionID')}
    parent = str(meta.get('traceparent') or '')
    parts = parent.split('-')
    if len(parts) == 4 and len(parts[1]) == 32 and len(parts[2]) == 16:
        out.update({'trace_id': parts[1], 'span_id': parts[2]})
    return {k: v for k, v in out.items() if v}


def invoke(args, meta=None):
    op = args.get('op')
    if op not in OPS:
        raise Refusal('INVALID_INPUT', f'op must be one of {sorted(OPS)}')
    return OPS[op](args, ids_of(meta))


# ---- MCP on stdio ----------------------------------------------------------------------------------------------------------
def respond(message_id, result=None, error=None):
    body = {'jsonrpc': '2.0', 'id': message_id, **({'error': error} if error else {'result': result})}
    with write_lock:
        sys.stdout.write(json.dumps(body) + '\n')
        sys.stdout.flush()


def handle_call(message_id, params):
    try:
        if params.get('name') != 'repair':
            raise Refusal('INVALID_INPUT', f'unknown tool {params.get("name")!r}')
        result = invoke(params.get('arguments') or {}, params.get('_meta'))
    except Refusal as refusal:
        result = refusal.body                # a refusal is an answer to act on, and a measured FAIL is not an error: never isError
    except Exception as error:               # the loop's state is on disk; say what broke here
        result = {'error': {'code': getattr(error, 'code', 'TOOL_FAILED'), 'message': f'{type(error).__name__}: {error}'[:600]}}
    # the text is what the model reads; the same object as structuredContent is what Core hands on as the tool's output
    # (where Trace and the execution journal read `acceptance`), whatever is appended to the text on the way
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
            respond(message_id, {'tools': [TOOL]})
        elif method == 'ping':
            respond(message_id, {})
        elif method == 'tools/call':
            threading.Thread(target=handle_call, args=(message_id, message.get('params') or {}), daemon=True).start()
        else:
            respond(message_id, error={'code': -32601, 'message': 'method not found'})


def main():
    global CFG, ARGS
    import mission
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default=mission.default_config(), help='The mission configuration (blender, plugin, state_root …).')
    parser.add_argument('--socket', default=str(Path.home() / '.local/state/cwk/protected/kernel.sock'), help='The cwk kernel the missions live in.')
    parser.add_argument('--call', nargs=2, metavar=('TOOL', 'JSON'))
    ARGS = parser.parse_args()
    CFG = json.loads(Path(ARGS.config).read_text()) if Path(ARGS.config).exists() else {}
    CFG.setdefault('lessons', str(state_root() / 'scene-loop' / 'lessons.jsonl'))
    if ARGS.call:
        try:
            print(json.dumps(invoke(json.loads(ARGS.call[1])), ensure_ascii=False, default=str))
        except Refusal as refusal:
            print(json.dumps(refusal.body, ensure_ascii=False))
            sys.exit(3)
    else:
        serve()


if __name__ == '__main__':
    main()
