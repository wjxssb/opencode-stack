"""The video worker (source/video/video_mcp.py) as a runtime adapter: the interface a video model will be reached
through, kept whole while no video model is installed.

  video.text_to_video / video.image_to_video / video.video_to_video
  task  {prompt, negative_prompt, keyframes: [png], package: Geometry Package dir, controls: [depth_control, normal_control,
         pose_control, mask_control, camera_control], mask_instances, frames: [first, last], fps, resolution: [w, h],
         allow_missing, params: {...passed to the backend as they are}}

One row per backend, model and mode. A row is what the backend states or what is measured of it: a remote service
without its key is UNCONFIGURED, a ComfyUI video workflow whose models are not installed is UNCONFIGURED (and its GPU is
judged by the device registry like any other), the CPU fixture is a FIXTURE that never passes for a model. A job that
cannot run is refused by the tool before it writes a job: no record, no output, nothing to mistake for a video.
"""
import hashlib
import json
from pathlib import Path

from ..contract import Adapter, WorkerError, call_tool, capability, sha256_json, write_durable

MODES = ('text_to_video', 'image_to_video', 'video_to_video')
CONTROLS = ('depth_control', 'normal_control', 'pose_control', 'mask_control', 'camera_control', 'multi_keyframe')
# the task fields a backend is given; the frozen interface (runtime/video-interface.json) lists the same, and a test keeps the two equal
TASK = ('prompt', 'negative_prompt', 'keyframes', 'package', 'controls', 'mask_instances', 'frames', 'fps', 'resolution', 'allow_missing', 'params')
CODES = {'MISSING_CAPABILITY': 'UNSUPPORTED_TASK', 'NOT_VALIDATED': 'INVALID_INPUT', 'TOO_LONG': 'INVALID_INPUT', 'PAID_BACKEND_REFUSED': 'PAID_REFUSED',
         'RESERVED_GPU': 'POLICY_REFUSED', 'NOT_IMPLEMENTED': 'BACKEND_UNAVAILABLE', 'controls need': 'INVALID_INPUT', 'mask_control needs': 'INVALID_INPUT',
         'idempotency_key refused': 'IDEMPOTENCY_CONFLICT'}
STATE = {'CREATED': 'QUEUED', 'QUEUED': 'QUEUED', 'RUNNING': 'RUNNING', 'VERIFYING': 'VERIFYING', 'RECOVERABLE': 'RECOVERABLE',
         'SUCCEEDED': 'SUCCEEDED', 'FAILED': 'FAILED', 'CANCELLED': 'CANCELLED'}


class Video(Adapter):
    kind, transport, version = 'worker', 'cli', 'video-1'
    offers = ('video.',)

    def __init__(self, id, args, runtime):
        super().__init__(id, args, runtime)
        given = list(args['tool_args'])
        # the tool's own default when the configuration names no home (the installed MCP server is started without one);
        # it is then passed explicitly, so the adapter and the tool it starts cannot read two different job stores
        if '--home' not in given:
            given += ['--home', str(Path.home() / '.local/share/opencode-video')]
        self.argv = [args.get('python', 'python3'), '-B', args['tool'], *given]
        self.home = Path(given[given.index('--home') + 1])
        self.backends = Path(args['tool_args'][args['tool_args'].index('--backends') + 1])
        self.ledger = Path(args['jobs'])

    def discover(self):
        found = call_tool(self.argv, 'capabilities', {}, timeout=240)
        try:
            listed = {b['id']: b for b in json.loads(self.backends.read_text()).get('backends', [])}
        except (OSError, ValueError):
            listed = {}
        for b in found.get('backends', []):
            b['registry'] = {k: listed.get(b['backend'], {}).get(k) for k in ('billing', 'auth_env', 'note', 'allow_paid_submission')}
        return found

    def each(self, found):
        """(row backend name, backend, model or template or None) for everything the tool lists."""
        for b in found.get('backends', []):
            if b.get('kind') == 'comfyui' and b.get('templates'):
                for t in b['templates']:
                    yield f'{b["backend"]}/{t["id"]}', b, t
            elif b.get('models'):
                for m in b['models']:
                    yield f'{b["backend"]}/{m["id"]}', b, m
            else:
                yield b['backend'], b, None

    def capabilities(self, found):
        rows = []
        if 'error' in found:
            return [capability(f'video.{mode}', media='video', tasks=[mode], inputs={}, outputs={'video': 'mp4'}, backend=None, cancel=True, resume=True)
                    for mode in MODES]
        for name, b, m in self.each(found):
            why = b.get('reason') or ''
            reg = b.get('registry') or {}
            paid = 'paid' in (b.get('billing'), reg.get('billing'))
            comfy = b.get('kind') == 'comfyui'
            common = dict(media='video', outputs={'video': 'mp4'}, backend=name, cancel=True, resume=True, cost='paid' if paid else 'free',
                          fixture=bool(b.get('fixture')), device={'uuid': b.get('device_uuid')} if b.get('device_uuid') else None,
                          external_service=None if comfy or b.get('fixture') else b.get('url'))
            inputs = {'prompt': 'text', 'keyframes': 'png', 'package': 'a validated Geometry Package (for controls)'}
            if comfy and m is not None:
                # a workflow template for the image worker's ComfyUI: what it would provide, what is missing for it, and
                # the fact that no graph of it has ever been submitted from here
                missing = [*(f'node {n}' for n in m.get('nodes_missing') or []), *(f'{folder} model matching /{pattern}/' for folder, pattern in (m.get('models_missing') or {}).items())]
                for mode in [c for c in m.get('would_provide', []) if c in MODES]:
                    rows.append(capability(f'video.{mode}', tasks=[mode, *(c for c in m.get('would_provide', []) if c in CONTROLS)], inputs=inputs,
                                           model={'name': m['id'], 'identity': None}, installed=not missing, configured=False,
                                           reason='; '.join([*(['not installed: ' + ', '.join(missing)] if missing else []),
                                                             'the submit path for a ComfyUI video workflow is not written and no graph of this template has been run']),
                                           note='a template, measured against this ComfyUI\'s nodes and model folders', **common))
                continue
            if m is not None:
                identity = hashlib.sha256(json.dumps([b.get('service'), b.get('url'), m.get('id')]).encode()).hexdigest()[:32]
                for mode in [c for c in m.get('capabilities', []) if c in MODES]:
                    rows.append(capability(f'video.{mode}', tasks=[mode, *(c for c in m.get('capabilities', []) if c in CONTROLS)], inputs=inputs,
                                           model={'name': m['id'], 'identity': identity, 'identity_by': 'the service and the model id it states'},
                                           limits=m.get('limits'), note=m.get('note'), **common))
                continue
            # nothing is known of its models: the interface is there, the backend is not
            no_key = why.startswith('no API key')
            for mode in MODES:
                rows.append(capability(f'video.{mode}', tasks=[mode], inputs=inputs, configured=not no_key,
                                       installed=no_key or not ('lists no model' in why or 'speaks' in why or 'no video workflow' in why),
                                       reason=why or None, note=reg.get('note'), **common))
        return rows

    def health(self, found):
        if 'error' in found:
            return {'ok': False, 'reason': found['error'][:400]}
        by = {}
        for name, b, m in self.each(found):
            why = b.get('reason') or ''
            down = 'not reachable' in why
            by[name] = {'ok': not down, **({'reason': why} if down else {})}
        return {'ok': True, 'by_backend': by}

    def validate(self, capability, task, found):
        problems = []
        mode = capability.split('.', 1)[-1]
        if mode not in MODES:
            return [f'{capability} is not something this adapter runs']
        keyframes = task.get('keyframes') or []
        if mode == 'image_to_video' and not keyframes:
            problems.append('image_to_video needs at least one keyframe')
        for k in keyframes:
            if not Path(k).is_file():
                problems.append(f'keyframe {k} does not exist')
        unknown = [c for c in task.get('controls') or [] if c not in CONTROLS]
        if unknown:
            problems.append(f'unknown controls {unknown}; known: {list(CONTROLS)}')
        if task.get('package') and not (Path(task['package']) / 'manifest.json').is_file():
            problems.append(f'{task["package"]} is not a Geometry Package (no manifest.json)')
        if task.get('controls') and not task.get('package'):
            problems.append('controls need package: a Geometry Package directory')
        return problems

    # ---- the adapter's own small map: key -> job, job -> what was asked ------------------------------------------------------
    def key_file(self, key):
        return self.ledger / 'keys' / (hashlib.sha256(key.encode()).hexdigest() + '.json')

    def held(self, key):
        try:
            return json.loads(self.key_file(key).read_text())
        except (OSError, ValueError):
            return None

    def note(self, job):
        try:
            return json.loads((self.ledger / 'jobs' / f'{job}.json').read_text())
        except (OSError, ValueError):
            return {}

    def tool_key(self, key):
        """The job the tool's own key record names (it is written before the job is posted)."""
        try:
            return json.loads((self.home / 'keys' / (hashlib.sha256(key.encode()).hexdigest() + '.json')).read_text()).get('job')
        except (OSError, ValueError):
            return None

    def submit(self, capability, task, key, row=None):
        request = sha256_json({'capability': capability, 'task': task, 'backend': (row or {}).get('backend')})
        held = self.held(key)
        if held:
            if held['request_sha256'] != request:
                raise WorkerError('IDEMPOTENCY_CONFLICT', f'key {key!r} already started {held["job"]} with another request')
            return {'job': held['job'], 'replayed': True}
        backend, _, model = (row or {}).get('backend', '').partition('/')
        args = {'backend': backend, 'mode': capability.split('.', 1)[1], 'idempotency_key': key, 'intent': str(task.get('intent') or capability)[:300],
                **({'model': model} if model else {}),
                **{k: task[k] for k in TASK if task.get(k) is not None}}
        try:
            view = call_tool(self.argv, 'submit', args, timeout=600, codes=CODES)
            job, replayed = view['job'], bool(view.get('idempotent_replay'))
        except WorkerError as e:
            job, replayed = self.tool_key(key), False
            if e.nothing_started or not job:
                raise
            # the tool holds a job for this key although the call failed (its answer was lost): follow that one
        write_durable(self.ledger / 'jobs' / f'{job}.json', {'job': job, 'key': key, 'capability': capability, 'backend': (row or {}).get('backend'),
                                                           'model': (row or {}).get('model'), 'request_sha256': request, 'task': task})
        write_durable(self.key_file(key), {'job': job, 'request_sha256': request})
        return {'job': job, 'replayed': replayed}

    def recover(self, key):
        held = self.held(key)
        return held['job'] if held else self.tool_key(key)

    def view(self, job, wait_s=0):
        try:
            return call_tool(self.argv, 'status', {'job': job, 'wait_s': wait_s}, timeout=120 + wait_s, codes=CODES)
        except WorkerError as e:
            if 'no job' in e.message or 'bad job id' in e.message:
                raise WorkerError('NO_SUCH_JOB', e.message)
            raise

    def state_of(self, view):
        state = STATE.get(view.get('state'), 'RUNNING')
        if state == 'RECOVERABLE' and 'never arrived' in str(view.get('check') or ''):
            return {'state': 'FAILED', 'detail': view['check']}
        return {'state': state, **({'progress': view['progress']} if view.get('progress') is not None else {}),
                **({'detail': view['check']} if view.get('check') else {})}

    def status(self, job):
        return self.state_of(self.view(job))

    def cancel(self, job, reason=''):
        try:
            view = call_tool(self.argv, 'cancel', {'job': job, 'reason': reason or 'cancelled through the runtime'}, timeout=60, codes=CODES)
        except WorkerError:
            view = self.view(job)
        return self.state_of(view)

    def result(self, job):
        view, note = self.view(job), self.note(job)
        state = self.state_of(view)
        plan = view.get('plan') or {}
        outputs = [{'role': 'video', **{k: o.get(k) for k in ('path', 'sha256', 'bytes', 'mime', 'probe')}} for o in view.get('outputs') or []]
        answer = {'state': state['state'], 'capability': note.get('capability') or f'video.{plan.get("mode")}', 'key': note.get('key'),
                  'backend': note.get('backend') or view.get('backend'), 'fixture': bool(view.get('fixture')),
                  'started': view.get('created'), 'finished': view.get('finished'),
                  'inputs': [{'role': name, **meta} for name, meta in (view.get('inputs') or {}).items()],
                  'outputs': outputs if state['state'] == 'SUCCEEDED' else [],
                  'producer': {'tool': 'video', 'home': str(self.home), 'job': job, 'backend_job_id': view.get('backend_job_id')},
                  'measures': {k: plan.get(k) for k in ('model', 'mode', 'controls', 'dropped', 'fps', 'resolution', 'frame_count', 'package_manifest_sha256')}}
        if note.get('model'):
            answer['model'] = note['model']
        if outputs:
            checks = [{'check': f'{Path(o["path"]).name}: the hash the backend stated, and ffprobe reads a video stream', 'pass': bool((o.get('probe') or {}).get('codec'))}
                      for o in outputs]
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if all(c['pass'] for c in checks) else 'mismatch', 'checks': checks,
                                      'means': 'the file is the one the backend delivered and it is a readable video; it does not say what the video shows'}
        if state['state'] == 'FAILED':
            answer['error'] = {'code': 'WORKER_FAILED', 'message': str(view.get('error') or state.get('detail') or 'the video backend failed')[:800]}
        return answer


ADAPTER = Video
