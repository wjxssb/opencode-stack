"""The image worker (ComfyUI on the image GPU) as a runtime adapter. Everything ComfyUI-specific stays in the comfy tool
(node ids, the graph, model file names); this adapter speaks the standard image task and translates:

  task  {prompt, width, height, seed, steps, references: [png], image, mask, strength, count, reference_megapixels,
         timeout_s, model_options: {...passed to the tool as they are}}

  image.text_to_image    a picture from a prompt
  image.reference_edit   a picture from a prompt and up to N reference pictures (multi-reference; the references are
                         READ by the model as pictures: a clay or depth picture given this way is a hint, not a control)
  image.image_to_image   an existing picture changed (strength)
  image.inpaint          an existing picture changed under a mask
  image.keyframes        several candidates of one keyframe (anchor generation)
  image.structure_control  depth / edge / normal as a true model condition (a ControlNet or model patch): listed so the
                         difference is explicit; UNSUPPORTED unless the worker reports a control model

A job is one waiting call of the tool run as a command (so the tool's own device sampler measures the run), with the
job's key as the tool's idempotency key: a job started again after a crash is answered by the run ComfyUI already
holds, never submitted twice. A lost command is settled by asking the tool for the run the key names (it only looks).
"""
import hashlib
import json
import struct
from pathlib import Path

from ..contract import Adapter, CommandJobs, WorkerError, call_tool, capability, file_entry

DONE = {'completed': 'SUCCEEDED', 'cancelled': 'CANCELLED', 'failed': 'FAILED', 'no_output': 'FAILED'}
TOOLS = {'image.text_to_image': 'generate_image', 'image.reference_edit': 'generate_image', 'image.image_to_image': 'edit_image',
         'image.inpaint': 'edit_image', 'image.keyframes': 'keyframes'}


def png_size(path):
    with open(path, 'rb') as f:
        head = f.read(24)
    if head[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    return struct.unpack('>II', head[16:24])


class ImageComfy(Adapter):
    kind, transport, version = 'worker', 'cli', 'image-comfy-1'
    offers = ('image.',)

    def __init__(self, id, args, runtime):
        super().__init__(id, args, runtime)
        self.argv = [args.get('python', 'python3'), '-B', args['tool'], *args['tool_args']]
        self.home = Path(args['tool_args'][args['tool_args'].index('--home') + 1])
        self.jobs = CommandJobs(Path(args['jobs']))

    def discover(self):
        return call_tool(self.argv, 'capabilities', {}, timeout=90)

    def capabilities(self, found):
        ops, flow, device = found.get('operations') or {}, found.get('workflow') or {}, found.get('device') or {}
        models = found.get('models') or {}
        installed = bool(flow) and flow.get('unet') in models.get('unet', []) and flow.get('text_encoder') in models.get('text_encoder', []) \
            and flow.get('vae') in models.get('vae', [])
        missing = None if installed or 'error' in found else f'the workflow\'s models are not all installed ({flow.get("unet")}, {flow.get("text_encoder")}, {flow.get("vae")})'
        # what would run, by name: the model files and the graph the tool builds. A changed file under the same name is
        # caught by the run receipts (they carry each file's sha256), not by this identity.
        identity = hashlib.sha256(json.dumps([flow.get('unet'), flow.get('text_encoder'), flow.get('vae'), flow.get('graph_sha256')]).encode()).hexdigest()[:32] if flow else None
        model = {'name': flow.get('name'), 'version': found.get('tool_version'), 'identity': identity, 'identity_by': 'model file names and the graph hash',
                 'files': {k: flow.get(k) for k in ('unet', 'text_encoder', 'vae')}} if flow else None
        limits = {**(found.get('limits') or {}), 'vram_budget_mib': (found.get('policy') or {}).get('vram_budget_mib')}
        common = dict(media='image', backend=f'ComfyUI {(found.get("comfyui") or {}).get("version", "")}'.strip(), model=model,
                      device={'uuid': device.get('uuid') or self.args.get('device_uuid'), 'host': device.get('host') or self.args.get('device_host')},
                      resources={'vram_mib': self.args.get('vram_peak_mib'), 'exclusive': True,
                                 'guard': 'the worker refuses a job while other processes leave less than its budget, and unloads its models after a failure'},
                      installed=installed or 'error' in found, cancel=True, resume=True, cost='free', limits=limits)
        picture = {'image': 'png'}

        def row(name, tasks, inputs, flag, why=None):
            return capability(name, tasks=tasks, inputs=inputs, outputs=picture, supported=bool(ops.get(flag, 'error' in found)),
                              reason=missing or (None if ops.get(flag, True) else why or f'the worker reports {flag} false'), **common)
        control = (found.get('geometry_control') or {}).get('controlnet_models') or []
        return [
            row('image.text_to_image', ['text_to_image'], {'prompt': 'text'}, 'generate'),
            row('image.reference_edit', ['reference_edit', 'multi_reference'], {'prompt': 'text', 'references': f'1-{ops.get("references", 0)} png, read as pictures'},
                'reference_compose'),
            row('image.image_to_image', ['image_to_image'], {'prompt': 'text', 'image': 'png', 'strength': '0-1'}, 'img2img'),
            row('image.inpaint', ['inpaint'], {'prompt': 'text', 'image': 'png', 'mask': 'png'}, 'inpaint_mask'),
            row('image.keyframes', ['anchor_generation', 'keyframes'], {'prompt': 'text', 'references': 'png', 'count': f'1-{(found.get("limits") or {}).get("candidates", 1)}'},
                'keyframes'),
            capability('image.structure_control', tasks=['depth_control', 'edge_control', 'normal_control'],
                       inputs={'prompt': 'text', 'depth | edges | normal': 'a picture the model is CONDITIONED on'}, outputs=picture,
                       supported=bool(control) and bool(ops.get('depth_conditioning') or ops.get('normal_conditioning')),
                       reason=None if control else (found.get('geometry_control') or {}).get('note')
                       or 'no control model is installed: a structure picture can only be given as a reference, which is a hint and not a condition',
                       **common),
        ]

    def health(self, found):
        if 'error' in found:
            return {'ok': False, 'reason': found['error'][:400]}
        device = found.get('device') or {}
        if found.get('device_ok') is False:
            return {'ok': False, 'reason': found.get('device_problem') or 'ComfyUI is not on the device it must be on'}
        # the tool's own rule before a job (its DEVICE_BUSY), read here so the row says it before anything is submitted:
        # the device is the right one, and other processes leave less of it than the worker's budget
        budget = (found.get('policy') or {}).get('vram_budget_mib') or 0
        others = device.get('others_mib') or 0
        if device.get('present') and budget and (device.get('memory_total_mib') or 0) - others < budget:
            return {'ok': False, 'resource': True,
                    'reason': f'other processes hold {others} MiB of {device.get("name") or "the device"}; the worker needs {budget} MiB of {device.get("memory_total_mib")}'}
        return {'ok': True, 'queue': found.get('queue'), 'memory_used_mib': device.get('memory_used_mib')}

    def validate(self, capability, task, found):
        problems, limits = [], found.get('limits') or {}
        if capability not in TOOLS:
            return [f'{capability} is not something this adapter runs']
        if not str(task.get('prompt') or '').strip():
            problems.append('prompt is empty')
        lo, hi = limits.get('side', [64, 4096])
        for side in ('width', 'height'):
            v = task.get(side)
            if v is not None and (not isinstance(v, int) or v % limits.get('multiple_of', 16) or not lo <= v <= hi):
                problems.append(f'{side} must be a multiple of {limits.get("multiple_of", 16)} from {lo} to {hi}')
        references = task.get('references') or []
        if capability == 'image.reference_edit' and not references:
            problems.append('references is empty: reference_edit needs at least one picture')
        if len(references) > limits.get('references', 5):
            problems.append(f'at most {limits.get("references", 5)} references')
        for name in ('image', 'mask'):
            needed = capability in ('image.image_to_image', 'image.inpaint') and (name == 'image' or capability == 'image.inpaint')
            if needed and not task.get(name):
                problems.append(f'{name} is required')
        for p in [*references, *(task[n] for n in ('image', 'mask') if task.get(n))]:
            if not Path(p).is_file():
                problems.append(f'{p} does not exist')
            elif png_size(p) is None:
                problems.append(f'{p} is not a PNG')
        if task.get('image') and task.get('mask') and not problems and png_size(task['image']) != png_size(task['mask']):
            problems.append('image and mask differ in size')
        count = task.get('count', 1)
        if capability == 'image.keyframes' and not 1 <= count <= limits.get('candidates', 4):
            problems.append(f'count must be 1 to {limits.get("candidates", 4)}')
        steps = task.get('steps')
        if steps is not None and not limits.get('steps', [1, 64])[0] <= steps <= limits.get('steps', [1, 64])[1]:
            problems.append('steps out of range')
        return problems

    def tool_args(self, capability, task, key):
        """The standard task as this tool's arguments: the one place where its names are known."""
        a = {'prompt': task['prompt'], 'idempotency_key': key, 'wait': True, 'timeout_s': int(task.get('timeout_s', 1500)), 'cancel_on_timeout': True,
             'intent': str(task.get('intent') or capability)[:300], **(task.get('model_options') or {})}
        for name in ('seed', 'steps', 'reference_megapixels'):
            if task.get(name) is not None:
                a[name] = task[name]
        if task.get('references'):
            a['references'] = [str(Path(p).resolve()) for p in task['references']]
        if capability in ('image.image_to_image', 'image.inpaint'):
            a['image'] = str(Path(task['image']).resolve())
            if capability == 'image.inpaint':
                a['mask'] = str(Path(task['mask']).resolve())
            if task.get('strength') is not None:
                a['denoise'] = task['strength']
        else:
            for side in ('width', 'height'):
                if task.get(side):
                    a[side] = task[side]
        if capability == 'image.keyframes':
            a['count'] = int(task.get('count', 1))
        return a

    def submit(self, capability, task, key, row=None):
        before = self.jobs.find(key)
        args = self.tool_args(capability, task, key)
        job = self.jobs.start(key, {'capability': capability, 'task': task}, [*self.argv, '--call', TOOLS[capability], json.dumps(args)],
                              env={'CUDA_VISIBLE_DEVICES': ''}, extra={'capability': capability, 'tool': TOOLS[capability]})
        return {'job': job, 'replayed': before is not None}

    def recover(self, key):
        return self.jobs.find(key)

    # ---- what the tool's own records say ---------------------------------------------------------------------------------
    def named(self, key):
        """[(graph, run)] the tool's idempotency records name for this job (one, or one per keyframe candidate)."""
        def held(k):
            p = self.home / 'idempotency' / (hashlib.sha256(k.encode()).hexdigest() + '.json')
            try:
                return json.loads(p.read_text())
            except (OSError, ValueError):
                return None
        first = held(key)
        if not first or not first.get('graph'):
            return []
        if str(first.get('run', '')).startswith('keyframes-'):
            subs = [held(f'{key}#{i}') for i in range(16)]
            return [(s['graph'], s['run']) for s in subs if s and s.get('run')]
        return [(first['graph'], first['run'])] if first.get('run') else []

    def looked_up(self, record):
        """Every run of this job as the tool's records hold it now (run_status only looks; it settles a run whose
        driver died from what ComfyUI holds, and never submits)."""
        return [call_tool(self.argv, 'run_status', {'graph': g, 'run': r, 'previews': 0}, timeout=120) for g, r in self.named(record['key'])]

    def views(self, record):
        """For following a job: what the waiting call printed, or (the call was lost) what the records say."""
        body = self.jobs.answer(record['job'])
        return (body.get('candidates') or [body]) if body is not None else self.looked_up(record)

    def status(self, job):
        record, state = self.jobs.record(job), self.jobs.state(job)
        if state['state'] in ('RUNNING', 'CANCELLED'):
            return state
        runs = self.views(record)
        if not runs:
            return {'state': 'FAILED', 'detail': self.jobs.log_tail(job, 400)}
        states = [DONE.get(r.get('status'), 'RUNNING') for r in runs]
        if 'RUNNING' in states:
            # the command is gone and ComfyUI still holds the run: it goes on, followed by looking
            return {'state': 'RUNNING', 'driver_lost': True, 'comfy': [r.get('status') for r in runs]}
        return {'state': 'SUCCEEDED' if all(s == 'SUCCEEDED' for s in states) else 'CANCELLED' if 'CANCELLED' in states else 'FAILED'}

    def cancel(self, job, reason=''):
        record = self.jobs.record(job)
        self.jobs.cancel(job, reason, grace=5)     # first the command driving it, then the run itself at ComfyUI
        for graph, run in self.named(record['key']):
            try:
                call_tool(self.argv, 'run_cancel', {'graph': graph, 'run': run, 'reason': reason or 'cancelled through the runtime'}, timeout=60)
            except WorkerError:
                pass
        return self.status(job)

    def result(self, job):
        record = self.jobs.record(job)
        state = self.status(job)
        runs = self.looked_up(record)       # the full records: file hashes, model hashes, the tool's own verification
        task = record['request']['task']
        outputs, checks, peaks = [], [], []
        for r in runs:
            for o in r.get('outputs') or []:
                outputs.append({'role': 'image', 'path': o['path'], 'sha256': o.get('sha256'), 'width': o.get('width'), 'height': o.get('height'),
                                'seed': r.get('seed'), 'run': r.get('run')})
            v = (r.get('verifications') or [None])[-1]
            if v:
                checks.append({'check': f'run {r.get("run")}: what ComfyUI embedded in the file against the receipt', 'pass': v.get('state') == 'consistent',
                               'state': v.get('state')})
            if (r.get('device') or {}).get('measured'):
                peaks.append(r['device'].get('vram_peak_mib'))
        inputs = [file_entry(p, role) for role, ps in (('reference', task.get('references') or []), ('image', [task['image']] if task.get('image') else []),
                                                       ('mask', [task['mask']] if task.get('mask') else [])) for p in ps if Path(p).is_file()]
        answer = {'state': state['state'], 'capability': record['capability'], 'key': record['key'], 'started': record['started'], 'inputs': inputs,
                  'outputs': outputs if state['state'] == 'SUCCEEDED' else [],
                  'producer': {'tool': 'comfy', 'home': str(self.home), 'runs': [{'graph': r.get('graph'), 'run': r.get('run'), 'status': r.get('status')} for r in runs],
                               'graph': runs[0].get('graph') if runs else None},
                  'seconds': max((r.get('seconds') or 0 for r in runs), default=None) if len(runs) == 1 else sum(r.get('seconds') or 0 for r in runs) or None,
                  'measures': {'seeds': [r.get('seed') for r in runs], 'vram_peak_mib': max((p for p in peaks if p), default=None),
                               'prompt_sha256': hashlib.sha256(str(task.get('prompt', '')).encode()).hexdigest(),
                               'parameters': {k: task.get(k) for k in ('width', 'height', 'steps', 'strength', 'count', 'reference_megapixels', 'model_options') if task.get(k) is not None},
                               'model_files': [{k: m.get(k) for k in ('name', 'sha256', 'state')} for m in (runs[0].get('models') or [])] if runs else []}}
        if checks:
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if all(c['pass'] for c in checks) else 'mismatch', 'checks': checks,
                                      'means': 'the files are the ones ComfyUI wrote for the submitted graph; it does not say what the pictures show'}
        if state['state'] == 'FAILED':
            words = '; '.join(str(r.get('error')) for r in runs if r.get('error')) or state.get('detail') or self.jobs.log_tail(job, 600)
            words = words.strip().splitlines()[-1] if words.strip() else 'the image worker failed'
            code = 'RESOURCE_UNAVAILABLE' if 'DEVICE_BUSY' in words or 'budget' in words or 'out of memory' in words.lower() \
                else 'TIMEOUT' if 'timeout' in words.lower() else 'WORKER_FAILED'
            answer['error'] = {'code': code, 'message': words[:800]}
        return answer


ADAPTER = ImageComfy
