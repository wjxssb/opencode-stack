"""The frame renderer and the appearance store, reached as a runtime adapter: the frame tools' own command lines, one
command job each, so a shot is rendered, verified, encoded and its appearance kept the same way whoever asks.

  frame.render      {package, prompt, mode?: A|B|C|D|E, frames?: [first, last], shot?, workdir?, scale?, preset?, every?,
                     seed?, candidates?, repair_rounds?, guide?, structure?, look_candidates?, reference_megapixels?,
                     thresholds?, assets?: an appearance store, verify?, memory?, model_repair?, prefer_memory?,
                     inpaint_references?, atlas?, crops?}                       → frames/frame_NNNNNN.png and their record
  frame.verify      {package, workdir, scale?, thresholds?, label?, clay?}      → the verifier's report
  frame.encode      {workdir, out?, fps?, crf?, codec?: h264|h265, size?, expect?, allow_duplicates?}   → a video file
  appearance.read   {store, op: status|query|versions|journal|verify, key?, version?, package?, scale?, observations?}
  appearance.write  {store, op: apply-diff|update|rollback|archive|restore|confirm|budget, diff?, package?, frame?,
                     picture?, replace?, scale?, version?, key?, why?, versions?, megabytes?}

frame.render makes its pictures on the image worker: the frame tool calls the same comfy tool the registry's image
adapter is configured with (`image`: that adapter's id), and the row needs that adapter's rows to be usable. Which GPU
that is, and its budget, are the image adapter's and the device registry's; nothing here names a device. Everything
else here is CPU work: geometry reprojection, verification, FFmpeg with a software encoder.

A shot's working directory belongs to `shot` (or `workdir`, or the key): a job started again for the same shot
continues from the shot's ledger, whatever its key, and two renders of one directory cannot run together (the second is
refused before it starts anything).

Execution and quality are separate facts: a render that ended is SUCCEEDED, and what the verifier found in it is the
receipt's verification. A shot with findings is `mismatch`: it is delivered, and it does not count as a verified run.
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from ..contract import Adapter, CommandJobs, WorkerError, capability, file_entry, origin_of, sha256_file

CPU_ENV = {'CUDA_VISIBLE_DEVICES': '', 'NVIDIA_VISIBLE_DEVICES': 'void'}
SOURCES = ('framerender/render.py', 'framerender/worker.py', 'framerender/appearance.py', 'framerender/store.py', 'framerender/reproject.py',
           'framerender/propagate.py', 'framerender/verify.py', 'framerender/encode.py', 'framerender/package.py', 'ops/render_shot.py',
           'ops/verify_shot.py', 'ops/encode_shot.py', 'ops/appearance_memory.py')
MODES = ('A', 'B', 'C', 'D', 'E')
# task field -> the tool's option; True: the flag is given when the field is true, False: when it is false
RENDER_VALUES = {'scale': '--scale', 'preset': '--preset', 'every': '--every', 'seed': '--seed', 'candidates': '--candidates',
                 'repair_rounds': '--repair-rounds', 'guide': '--guide', 'structure': '--structure', 'look_candidates': '--look-candidates',
                 'reference_megapixels': '--reference-megapixels', 'thresholds': '--thresholds', 'assets': '--assets'}
RENDER_FLAGS = {'verify': ('--no-verify', False), 'memory': ('--no-memory', False), 'model_repair': ('--no-model-repair', False),
                'atlas': ('--no-atlas', False), 'crops': ('--no-crops', False), 'prefer_memory': ('--prefer-memory', True),
                'inpaint_references': ('--inpaint-references', True)}
CHOICES = {'guide': ('memory', 'scene', 'tint', 'clay'), 'structure': ('edges', 'depth'), 'codec': ('h264', 'h265'), 'replace': ('lower', 'all')}
READS = ('status', 'query', 'versions', 'journal', 'verify')
WRITES = {'apply-diff': ('diff',), 'update': ('package', 'frame', 'picture'), 'rollback': ('version',), 'archive': ('key',), 'restore': ('key',),
          'confirm': ('key',), 'budget': ()}
SOFT = {'frame.verify': 1}      # an exit status that is a finding, not a failure (appearance.read verify: see settled)
RENDER_EXITS = {3: 'WORKER_FAILED', 4: 'CANCELLED', 5: 'RESOURCE_UNAVAILABLE'}


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


class Frame(Adapter):
    kind, transport, version = 'renderer', 'cli', 'frame-1'
    offers = ('frame.', 'appearance.')

    def __init__(self, id, args, runtime):
        super().__init__(id, args, runtime)
        self.frame = Path(args['frame'])
        self.python = args['python']
        self.work = Path(args['work'])
        self.jobs = CommandJobs(Path(args.get('jobs') or self.work / 'runtime-jobs'))

    # ---- what is there ------------------------------------------------------------------------------------------------
    def cpu(self):
        """The job environment: the device registry's CPU worker entry under the adapter's own, which hides every GPU. The
        pictures are made by the image worker's own process on its own device; nothing started here can see one."""
        registered = ((self.runtime.devices().get('cpu') or {}).get(self.args.get('cpu_worker', 'frank')) or {}).get('env') or {}
        return {**registered, **CPU_ENV}

    def worker(self):
        """The comfy tool the shots are generated with: the registry's image adapter's own (one place says where the image
        worker is), or the one named here (a fixture for tests: the rows then say so)."""
        if isinstance(self.args.get('worker'), dict):
            w = self.args['worker']
            return {'comfy': w['tool'], 'comfy_args': list(w.get('tool_args') or []), 'python': w.get('python', 'python3')}, None
        image = self.runtime.adapters.get(self.args.get('image') or '')
        if image is None:
            return None, f'the image adapter {self.args.get("image")!r} is not in the worker config'
        return {'comfy': image.args['tool'], 'comfy_args': list(image.args.get('tool_args') or []), 'python': image.args.get('python', 'python3')}, None

    def image_model(self):
        """The identity of the model the image adapter would generate with now, or None."""
        image = self.args.get('image')
        if not image or image not in self.runtime.adapters:
            return None
        try:
            rows = self.runtime.adapters[image].capabilities(self.runtime.found(image))
        except Exception:
            return None
        return next(((r.get('model') or {}).get('identity') for r in rows if r['capability'] == 'image.keyframes'), None)

    def discover(self):
        found = {'frame': str(self.frame), 'problems': []}
        missing = [s for s in SOURCES if not (self.frame / s).is_file()]
        if missing:
            found['problems'].append(f'the frame renderer at {self.frame} lacks {", ".join(missing)}')
            return found
        digest = hashlib.sha256()
        for s in SOURCES:
            digest.update((self.frame / s).read_bytes())
        found['sources'] = digest.hexdigest()[:32]
        text = (self.frame / SOURCES[0]).read_text()
        found['renderer'] = next((m.group(1) for m in [re.search(r"^VERSION = '([^']+)'", text, re.M)] if m), None)
        try:
            out = subprocess.run([self.python, '-B', '-c', 'import numpy, OpenImageIO; print(numpy.__version__)'], capture_output=True, text=True,
                                 timeout=60, env={**os.environ, **self.cpu()})
            found['python'] = out.returncode == 0
            if not found['python']:
                found['problems'].append(f'{self.python} cannot import numpy and OpenImageIO')
        except (OSError, subprocess.TimeoutExpired) as e:
            found['python'] = False
            found['problems'].append(f'{self.python} does not run ({type(e).__name__})')
        try:
            out = subprocess.run(['ffmpeg', '-hide_banner', '-version'], capture_output=True, text=True, timeout=30)
            found['ffmpeg'] = out.stdout.splitlines()[0][:80] if out.returncode == 0 and out.stdout else None
        except (OSError, subprocess.TimeoutExpired):
            found['ffmpeg'] = None
        worker, why = self.worker()
        found['worker'] = bool(worker) and Path(worker['comfy']).is_file()
        found['worker_problem'] = why or (None if found['worker'] else f'the comfy tool {worker["comfy"]} does not exist')
        found['image_model'] = self.image_model()
        return found

    def capabilities(self, found):
        ready = bool(found.get('sources')) and bool(found.get('python'))
        broken = found.get('error') or '; '.join(found.get('problems') or []) or None
        fixture = bool(self.args.get('fixture'))

        def model(*more):
            if not found.get('sources'):
                return None
            identity = hashlib.sha256('|'.join([found['sources'], *map(str, more)]).encode()).hexdigest()[:32]
            return {'name': 'opencode frame renderer', 'version': found.get('renderer'), 'identity': identity,
                    'identity_by': 'the frame renderer\'s sources' + (' and the image model' if more else '')}
        cpu = {'kind': 'cpu', 'worker': self.args.get('cpu_worker', 'frank')}
        light = {'vram_mib': 0, 'ram_mib': 2048}

        def row(name, tasks, inputs, outputs, installed=ready, reason=broken, **more):
            return capability(name, tasks=tasks, inputs=inputs, outputs=outputs, installed=installed or 'error' in found,
                              reason=None if installed else reason, device=cpu, cost='free', **{'resources': light, **more})
        image = isinstance(self.args.get('worker'), dict) or bool(self.args.get('image'))
        return [
            row('frame.render', ['shot_frames'], {'package': 'a Geometry Package', 'prompt': 'text', 'mode': 'A|B|C|D|E', 'frames': '[first, last]'},
                {'frame': 'png, one per frame', 'frame_record': 'json', 'shot_status': 'json', 'verification_report': 'json'},
                media='frames', backend='frame-renderer', model=model(found.get('image_model')), configured=image,
                installed=ready and bool(found.get('worker')), reason=broken or found.get('worker_problem') or 'no image worker is configured for the frame renderer',
                fixture=fixture, resume=True, requires=() if isinstance(self.args.get('worker'), dict) else ('image.keyframes', 'image.inpaint'),
                resources={'vram_mib': 0, 'ram_mib': 2048, 'note': 'the pictures are made on the image worker, within the image adapter\'s budget'},
                limits={'modes': list(MODES), 'structure': 'edges and depth are given to the model as a reference picture: a hint, not a condition'},
                note='the same shot continues from its ledger; frames are generated by the image model, placed by the package\'s geometry'),
            row('frame.verify', ['shot_verification'], {'package': 'a Geometry Package', 'workdir': 'a rendered shot'}, {'verification_report': 'json'},
                media='frames', backend='python', model=model()),
            row('frame.encode', ['video_encode'], {'workdir': 'a rendered shot'}, {'video': 'mp4', 'encode_record': 'json'},
                media='video', backend='ffmpeg-software', model=model(found.get('ffmpeg')), installed=ready and bool(found.get('ffmpeg')),
                reason=broken or 'ffmpeg is not installed', limits={'codecs': list(CHOICES['codec'])},
                note='libx264 / libx265 on the CPU; frames in, a file out: no model, no GPU encoder'),
            row('appearance.read', ['appearance_memory'], {'store': 'an appearance store', 'op': '|'.join(READS)}, {'appearance_answer': 'json'},
                media='appearance', backend='python', model=model(), resources={'vram_mib': 0, 'ram_mib': 512}),
            row('appearance.write', ['appearance_memory'], {'store': 'an appearance store', 'op': '|'.join(WRITES)}, {'appearance_answer': 'json'},
                media='appearance', backend='python', model=model(), resources={'vram_mib': 0, 'ram_mib': 1024},
                note='every change is a journal row and a new version; the one before stays until the budget evicts it'),
        ]

    def health(self, found):
        return {'ok': True, 'renderer': found.get('renderer'), 'problems': found.get('problems') or []}

    def validate(self, capability, task, found):
        problems = []

        def package(name='package'):
            root = Path(task.get(name) or '')
            if not (root / 'manifest.json').is_file():
                problems.append(f'{name}: {root} is not a Geometry Package (no manifest.json)')

        def rendered():
            root = Path(task.get('workdir') or '')
            if not (root / 'frames.json').is_file():
                problems.append(f'workdir: {root} holds no rendered shot (no frames.json)')
        for name, allowed in CHOICES.items():
            if task.get(name) is not None and task[name] not in allowed:
                problems.append(f'{name} is one of {", ".join(allowed)}')
        if capability == 'frame.render':
            package()
            if not str(task.get('prompt') or '').strip():
                problems.append('prompt: a shot needs one')
            if task.get('mode', 'D') not in MODES:
                problems.append(f'mode is one of {", ".join(MODES)}')
            f = task.get('frames')
            if f is not None and not (isinstance(f, list) and len(f) == 2 and all(isinstance(x, int) and x > 0 for x in f) and f[0] <= f[1]):
                problems.append('frames must be [first, last]')
            for name in ('thresholds',):
                if task.get(name) and not Path(task[name]).is_file():
                    problems.append(f'{name}: {task[name]} does not exist')
        elif capability == 'frame.verify':
            package()
            rendered()
        elif capability == 'frame.encode':
            rendered()
        elif capability in ('appearance.read', 'appearance.write'):
            op, store = task.get('op'), Path(task.get('store') or '')
            if not (store / 'store.json').is_file():
                problems.append(f'store: {store} is not an appearance store (no store.json)')
            allowed = READS if capability == 'appearance.read' else tuple(WRITES)
            if op not in allowed:
                problems.append(f'op is one of {", ".join(allowed)}' + (' (changes are appearance.write)' if op in WRITES else ''))
            for need in WRITES.get(op, ()):
                if task.get(need) in (None, ''):
                    problems.append(f'{op} needs {need}')
            for name in ('diff', 'picture'):
                if task.get(name) and not Path(task[name]).is_file():
                    problems.append(f'{name}: {task[name]} does not exist')
            if task.get('package'):
                package()
        else:
            problems.append(f'{capability} is not something this adapter runs')
        return problems

    # ---- jobs ---------------------------------------------------------------------------------------------------------
    def shot_dir(self, task, key):
        if task.get('workdir'):
            return Path(task['workdir'])
        return self.work / 'shots' / hashlib.sha256(str(task.get('shot') or origin_of(key)).encode()).hexdigest()[:16]

    def submit(self, capability, task, key, row=None):
        before = self.jobs.find(key)
        d = self.jobs.root / self.jobs.job_of(key)
        tool = lambda name: [self.python, '-B', '-W', 'ignore', self.frame / 'ops' / name]  # noqa: E731
        env = {**self.cpu(), 'APPEARANCE_BY': json.dumps({'runtime_job': f'{self.id}:{d.name}', 'key': key})}
        extra = {'capability': capability}
        if capability == 'frame.render':
            worker, why = self.worker()
            if worker is None:
                raise WorkerError('BACKEND_UNAVAILABLE', why)
            workdir = self.shot_dir(task, key)
            given = {k: task[k] for k in ('package', 'prompt', 'mode', 'frames', *RENDER_VALUES, *RENDER_FLAGS) if task.get(k) is not None}
            request = {'capability': capability, 'task': given, 'workdir': str(workdir)}
            d.mkdir(parents=True, exist_ok=True)
            config = d / 'config.json'
            if not config.exists():
                config.write_text(json.dumps({**worker, 'prompt': task['prompt']}, indent=1))
            argv = [*tool('render_shot.py'), task['package'], workdir, config, '--mode', task.get('mode', 'D')]
            if task.get('frames'):
                argv += ['--frames', f'{task["frames"][0]}-{task["frames"][1]}']
            for name, flag in RENDER_VALUES.items():
                if task.get(name) is not None:
                    argv += [flag, task[name]]
            for name, (flag, when) in RENDER_FLAGS.items():
                if task.get(name) is not None and bool(task[name]) is when:
                    argv.append(flag)
            if self.args.get('watch_gpus', True):
                argv.append('--watch-gpus')
            extra.update(workdir=str(workdir), package=task['package'])
        elif capability == 'frame.verify':
            request = {'capability': capability, 'task': {k: task[k] for k in ('package', 'workdir', 'scale', 'thresholds', 'label', 'clay') if task.get(k) is not None}}
            argv = [*tool('verify_shot.py'), task['package'], task['workdir']]
            for name in ('scale', 'thresholds', 'label'):
                if task.get(name) is not None:
                    argv += [f'--{name}', task[name]]
            if task.get('clay'):
                argv.append('--clay')
            extra.update(workdir=task['workdir'], package=task['package'], report=str(Path(task['workdir']) / ('verify-clay' if task.get('clay') else 'verify') / 'report.json'))
        elif capability == 'frame.encode':
            out = str(task.get('out') or Path(task['workdir']) / 'video.mp4')
            request = {'capability': capability, 'task': {k: task[k] for k in ('workdir', 'fps', 'crf', 'codec', 'size', 'expect', 'allow_duplicates') if task.get(k) is not None},
                       'out': out}
            argv = [*tool('encode_shot.py'), task['workdir'], '--out', out]
            for name in ('fps', 'crf', 'codec', 'size', 'expect'):
                if task.get(name) is not None:
                    argv += [f'--{name}', task[name]]
            if task.get('allow_duplicates'):
                argv.append('--allow-duplicates')
            extra.update(workdir=task['workdir'], out=out)
        else:
            op = task['op']
            request = {'capability': capability, 'task': {k: v for k, v in task.items() if v is not None}}
            argv = [*tool('appearance_memory.py'), op, task['store']]
            if op == 'query' and task.get('key'):
                argv.append(task['key'])
            argv += [task[k] for k in WRITES.get(op, ())]
            options = {'status': ('package', 'scale'), 'verify': ('version',), 'update': ('replace', 'scale', 'why'), 'rollback': ('why',), 'archive': ('why',),
                       'restore': ('why',), 'confirm': ('why',), 'budget': ('versions', 'megabytes')}
            for name in options.get(op, ()):
                if task.get(name) is not None:
                    argv += [f'--{name}', task[name]]
            if op == 'query' and task.get('observations'):
                argv.append('--observations')
            extra.update(store=task['store'], op=op)
        job = self.jobs.start(key, request, argv, env=env, cwd=str(self.frame), extra=extra)
        return {'job': job, 'replayed': before is not None}

    def stdout(self, job):
        """What the tool printed, as JSON: its answer is the last thing it prints, one line or an indented block, after
        whatever it logged before."""
        try:
            lines = (self.jobs.dir(job) / 'stdout').read_text(errors='replace').strip().splitlines()
        except OSError:
            return None
        for i in range(len(lines) - 1, -1, -1):
            if lines[i][:1] in ('{', '['):           # a block opens at the start of a line; what is inside it is indented
                try:
                    return json.loads('\n'.join(lines[i:]))
                except ValueError:
                    pass
        return None

    def settled(self, job):
        """The job's state, with the exit statuses that are findings and not failures read as SUCCEEDED."""
        record, s = self.jobs.record(job), self.jobs.state(job)
        if s['state'] == 'FAILED' and not s.get('lost'):
            cap = record['capability']
            answer = self.stdout(job) if s.get('exit') == 1 else None
            if SOFT.get(cap) == s.get('exit') and isinstance(answer, dict) and 'counts' in answer:
                return record, {**s, 'state': 'SUCCEEDED', 'findings': True}
            if cap == 'appearance.read' and record.get('op') == 'verify' and isinstance(answer, dict) and answer.get('ok') is False:
                return record, {**s, 'state': 'SUCCEEDED', 'findings': True}
        return record, s

    def status(self, job):
        record, s = self.settled(job)
        if s['state'] == 'RUNNING' and record['capability'] == 'frame.render':
            shot = read_json(Path(record['workdir']) / 'status.json') or {}
            ledger = Path(record['workdir']) / 'ledger.jsonl'
            s['progress'] = {'shot': shot.get('state'), 'mode': shot.get('mode'), 'ledger_bytes': ledger.stat().st_size if ledger.exists() else 0}
        return s

    def held(self, workdir):
        """True while a render holds the shot's working directory."""
        try:
            with open(Path(workdir) / '.render.lock', 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        except OSError:
            return False

    def cancel(self, job, reason=''):
        record = self.jobs.record(job)
        s = self.jobs.cancel(job, reason, grace=5)
        if record['capability'] == 'frame.render' and s['state'] == 'CANCELLED':
            # the shell is gone; the renderer is cancelling what it has on the image worker and then lets go of the
            # shot. Wait for that: a cancel that returns while a picture is still being made is not one
            deadline = time.time() + float(self.args.get('cancel_wait_s', 90))
            while self.held(record['workdir']) and time.time() < deadline:
                time.sleep(0.2)
            if self.held(record['workdir']):
                try:
                    os.killpg(record['pid'], signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                s = {**s, 'note': 'the renderer did not let go of the shot in time and was killed; a run on the image worker may still be ending'}
        return s

    def recover(self, key):
        return self.jobs.find(key)

    def result(self, job):
        record, state = self.settled(job)
        cap, d = record['capability'], self.jobs.dir(job)
        answer = {'state': state['state'], 'capability': cap, 'key': record['key'], 'started': record['started'], 'producer': {'dir': str(d)},
                  'outputs': [], 'measures': {'exit': state.get('exit')}, 'device': {'kind': 'cpu'}}
        printed = self.stdout(job)
        if cap == 'frame.render':
            shot = read_json(Path(record['workdir']) / 'status.json') or {}
            answer['producer'].update(workdir=record['workdir'], renderer=shot.get('renderer'), code=shot.get('code'))
            answer['package'] = record['package']
        if state['state'] == 'FAILED':
            if state.get('lost'):
                answer['error'] = {'code': 'WORKER_LOST', 'message': 'the job\'s process is gone without an exit status'
                                   + ('; the shot continues from its ledger when it is started again' if cap == 'frame.render' else '')}
                return answer
            code = state.get('exit')
            words = self.jobs.log_tail(job, 700).strip()
            if cap == 'frame.render':
                answer['error'] = {'code': RENDER_EXITS.get(code, 'WORKER_FAILED'), 'message': (shot.get('reason') if shot.get('state') in ('failed', 'cancelled') and code in (3, 4)
                                                                                                else None) or words or 'the render failed without a message'}
                answer['measures'].update(stats=shot.get('stats'), mode=shot.get('mode'))
                if code == 4:          # the tool was signalled from somewhere else: the shot says cancelled
                    answer['state'] = 'CANCELLED'
            elif cap.startswith('appearance.') and code == 1 and isinstance(printed, dict) and printed.get('refused'):
                answer['error'] = {'code': 'POLICY_REFUSED', 'message': f'{printed["refused"]}: {printed.get("why")}', 'refused': printed['refused']}
            else:
                answer['error'] = {'code': 'INVALID_INPUT' if code == 2 else 'WORKER_FAILED', 'message': words[-1500:] or 'the job failed without a message'}
            return answer
        if state['state'] != 'SUCCEEDED':
            return answer
        if cap == 'frame.render':
            return self.rendered(d.name, record, answer, shot, printed)
        if cap == 'frame.verify':
            report = Path(record['report'])
            counts = (printed or {}).get('counts') or {}
            found = sum(counts.values())
            answer['inputs'] = [file_entry(Path(record['workdir']) / 'frames.json', 'frame_record')]
            answer['outputs'] = [e for e in [self.kept(d.name, report, 'verification_report')] if e]
            answer['seconds'] = (printed or {}).get('seconds')
            answer['measures'].update(counts=counts, note=(printed or {}).get('note'))
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if printed and not found else 'mismatch',
                                      'means': 'the frames measured against the package\'s geometry and against each other',
                                      'checks': [{'check': name, 'pass': n == 0, 'findings': n} for name, n in counts.items()]}
            return answer
        if cap == 'frame.encode':
            body = printed or {}
            probe, frames = body.get('probe') or {}, body.get('frames') or {}
            answer['inputs'] = [file_entry(Path(record['workdir']) / 'frames.json', 'frame_record')]
            answer['outputs'] = [file_entry(p, role) for p, role in ((record['out'], 'video'), (body.get('record'), 'encode_record')) if p and Path(p).is_file()]
            answer['seconds'] = body.get('seconds')
            answer['measures'].update(probe=probe, frames=frames, post=body.get('post'))
            checks = [{'check': 'every frame decodes', 'pass': bool(probe.get('decodes'))},
                      {'check': 'the file holds as many frames as the shot', 'pass': probe.get('frames') == frames.get('count'), 'detail': f'{probe.get("frames")} of {frames.get("count")}'},
                      {'check': 'the shot\'s frames are whole', 'pass': bool(frames.get('ok'))}]
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if all(c['pass'] for c in checks) else 'mismatch',
                                      'means': 'the file was probed and decoded after it was written', 'checks': checks}
            return answer
        # the appearance store: the tool's answer is the output
        out = d / 'answer.json'
        if not out.exists():
            out.write_text(json.dumps(printed, indent=1, ensure_ascii=False))
        answer['outputs'] = [file_entry(out, 'appearance_answer')]
        answer['measures'].update(op=record['op'], store=record['store'])
        if isinstance(printed, dict):
            answer['measures'].update({k: printed[k] for k in ('version', 'before', 'head', 'changed', 'rekeyed', 'ok', 'concurrent', 'evicted') if k in printed})
        if record['op'] == 'verify':
            ok = isinstance(printed, dict) and printed.get('ok') is True
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if ok else 'mismatch', 'means': 'every blob of the version was hashed',
                                      'checks': [{'check': 'the version\'s files match their hashes', 'pass': ok}]}
        else:
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent', 'means': 'the store answered; it checks its own journal chain on every open',
                                      'checks': [{'check': 'the store answered', 'pass': True}]}
        return answer

    def kept(self, job, path, role):
        """A shot's file as this job left it, kept with the job: the shot's own copy (its status, the frame record, the
        verifier's report) is rewritten by the next work on the shot, and a receipt names files that stay what they
        were. None when the shot's file is already newer than the job's end: then it is someone else's, not kept."""
        d, path = self.jobs.dir(job), Path(path)
        out = d / 'kept' / f'{path.parent.name}-{path.name}'
        if not out.exists():
            ended = d / 'exit'
            if not path.is_file() or (ended.exists() and path.stat().st_mtime > ended.stat().st_mtime + 2):
                return None
            out.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, out.with_suffix('.tmp'))
            os.replace(out.with_suffix('.tmp'), out)
        return file_entry(out, role, of=str(path))

    def rendered(self, job, record, answer, shot, printed):
        work = Path(record['workdir'])
        frames = read_json(work / 'frames.json') or {}
        rows = frames.get('frames') or []
        checks = [{'check': 'the shot\'s status is done', 'pass': shot.get('state') == 'done'}]
        wrong = [r['file'] for r in rows if not (work / r['file']).is_file() or sha256_file(work / r['file']) != r['sha256']]
        checks.append({'check': 'every frame is the file its record names', 'pass': bool(rows) and not wrong, 'detail': f'{len(rows) - len(wrong)} of {len(rows)}'})
        answer['inputs'] = [file_entry(Path(record['package']) / 'manifest.json', 'package_manifest')]
        answer['outputs'] = [e for e in (self.kept(job, work / 'frames.json', 'frame_record'), self.kept(job, work / 'status.json', 'shot_status')) if e]
        answer['outputs'] += [file_entry(work / r['file'], 'frame', frame=r['frame']) for r in rows if r['file'] not in wrong]
        verify = shot.get('verify') or {}
        if verify.get('path') and Path(verify['path']).is_file():
            answer['outputs'] += [e for e in [self.kept(job, verify['path'], 'verification_report')] if e]
        counts = verify.get('counts')
        found = sum(counts.values()) if counts else None
        if counts is None:
            checks.append({'check': 'the verifier measured the shot', 'pass': False, 'detail': 'the shot was rendered without verification'})
        else:
            checks += [{'check': name, 'pass': n == 0, 'findings': n} for name, n in counts.items()]
        stats = shot.get('stats') or {}
        answer['seconds'] = shot.get('seconds')
        answer['measures'].update(mode=shot.get('mode'), frames=shot.get('frames'), size=shot.get('size'), anchors=shot.get('anchors'), stats=stats,
                                  findings=counts, appearance=shot.get('appearance'), cpu_seconds=shot.get('cpu_seconds'), max_rss_mib=shot.get('max_rss_mib'))
        if stats.get('vram_peak_mib') is not None:
            answer['device'] = {'kind': 'cpu', 'image_worker_vram_peak_mib': stats['vram_peak_mib']}
        whole = all(c['pass'] for c in checks[:2])
        answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if whole and found == 0 else 'mismatch' if not whole or found else 'unverifiable',
                                  'means': 'the frames were hashed against their record; the verifier measured them against the package\'s geometry and each other',
                                  'checks': checks}
        if not whole:
            answer['state'] = 'FAILED'
            answer['error'] = {'code': 'OUTPUT_MISSING', 'message': f'the shot ended without its frames as recorded: {wrong[:3] or shot.get("state")}'}
        return answer


ADAPTER = Frame
