"""The V100 image worker as the frame renderer uses it (2026-11-09, the user: "V100 只负责必须运行生成模型的工作"):
comfy_mcp.py, run once per call (--call), so the frame renderer is a client of the same worker the agents use, with its
GPU checked by UUID, its VRAM budget, its refusal of paid nodes and its run records.

  anchor(...)    anchor.generate: a frame made from its clay picture, by img2img (the clay re-noised by `denoise`) or
                 by reference (generated from noise with the clay as a reference image), optionally with style
                 references (the first anchor), several seeds in one call for reference mode
  edit(...)      frame.refine / region.inpaint: an existing frame changed by img2img, under a mask where given
                 (white = may change), with references for the look

Pictures go out padded to multiples of 16 (edges repeated) and come back cropped. A job is submitted with wait false,
so its graph and run are known at once (`on_submit` hands them to the caller's ledger), then followed with run_status;
`cancel()` stops the job in ComfyUI, so a cancelled render does not go on generating. Every call is appended to
calls.jsonl: arguments, graph, run and status, the seconds, the device's memory peak, the hashes of what went in and out.
A job submitted without waiting is not measured by the worker's own sampler, so the renderer measures: the seconds
between the run's start and finish, and the device's memory read each second from its host's nvidia-smi by UUID
(DeviceWatch) while the run was there. An idempotency key makes a retried call (after a crash, a lost connection) replay the run instead of submitting it
again; a call that fails is recorded and raised, never retried here: the caller's budget decides.

What the model does not do is not claimed: it gets no depth or normal input (capabilities says so), only the picture.
"""
import datetime
import hashlib
import json
import os
import subprocess
import threading
import time

import numpy as np

from .imageio import read, write


class WorkerError(RuntimeError):
    pass


ENDED = ('completed', 'failed', 'cancelled', 'unknown', 'lost', 'error')      # a run's statuses nothing more is waited for


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def padded(shape):
    h, w = shape[:2]
    return (h + 15) // 16 * 16, (w + 15) // 16 * 16


def pad(img, fill=None):
    """img padded at the bottom and right to multiples of 16: edges repeated, or `fill`."""
    H, W = padded(img.shape)
    h, w = img.shape[:2]
    if (H, W) == (h, w):
        return img
    widths = ((0, H - h), (0, W - w)) + ((0, 0),) * (img.ndim - 2)
    return np.pad(img, widths, mode='edge') if fill is None else np.pad(img, widths, constant_values=fill)


def stamp(text):
    """The worker's time text (local time with its offset) as seconds since the epoch, or None."""
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%S%z').timestamp()
    except (TypeError, ValueError):
        return None


class DeviceWatch:
    """One GPU's memory and utilisation, read every second from nvidia-smi by UUID (on its host over ssh)."""

    def __init__(self, uuid, host=None, every_ms=1000):
        cmd = ['nvidia-smi', '--query-gpu=memory.used,utilization.gpu', '--format=csv,noheader,nounits', '-i', uuid, '-lms', str(every_ms)]
        if host:
            cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, *cmd]
        self.samples = []
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            try:
                used, busy = (int(v) for v in line.split(','))
            except ValueError:
                continue
            self.samples.append((time.time(), used, busy))

    def between(self, start, end=None):
        """{'vram_peak_mib', 'utilization_peak_pct', 'samples'} over a stretch of time, or None when nothing was read."""
        got = [(u, b) for t, u, b in self.samples if t >= start - 1 and (end is None or t <= end + 1)]
        if not got:
            return None
        return {'vram_peak_mib': max(u for u, _ in got), 'utilization_peak_pct': max(b for _, b in got), 'samples': len(got),
                'measured': True, 'by': 'the frame renderer: nvidia-smi on the device\'s host each second, by UUID'}

    def stop(self):
        self.proc.terminate()


class ImageWorker:
    def __init__(self, comfy, comfy_args, workdir, python='python3', timeout=3600, poll_s=2.0, on_submit=None, reference_megapixels=None):
        self.comfy, self.args, self.python, self.timeout, self.poll_s = comfy, list(comfy_args), python, timeout, poll_s
        self.dir = os.path.abspath(workdir)
        os.makedirs(os.path.join(self.dir, 'inputs'), exist_ok=True)
        self.log = os.path.join(self.dir, 'calls.jsonl')
        self.calls = 0
        self.on_submit = on_submit
        # the size references are read at (megapixels); None leaves the worker's own (1.0, whatever the output's size)
        self.reference_megapixels = reference_megapixels
        self.in_flight = {}
        self.stopping = False
        self.calling = False      # a call of the tool is in flight: a stop waits for its answer (see _tool)
        self.watch = None

    def _watch(self):
        if self.watch is None and '--device-uuid' in self.args:
            host = self.args[self.args.index('--device-host') + 1] if '--device-host' in self.args else None
            try:
                self.watch = DeviceWatch(self.args[self.args.index('--device-uuid') + 1], host)
            except OSError:
                self.watch = False
        return self.watch or None

    def call(self, tool, args, purpose):
        started = time.time()
        cmd = [self.python, '-B', self.comfy, *self.args, '--call', tool, json.dumps(args)]
        entry = {'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'tool': tool, 'purpose': purpose,
                 'args': {k: v for k, v in args.items() if k != 'prompt'}, 'prompt_sha256': hashlib.sha256(str(args.get('prompt', '')).encode()).hexdigest()}
        try:
            done = self._tool(cmd, self.timeout)
        except subprocess.TimeoutExpired:
            entry.update(status='timeout', seconds=round(time.time() - started, 1))
            self._record(entry)
            raise WorkerError(f'{tool} did not answer within {self.timeout} s')
        lines = [l for l in done.stdout.strip().splitlines() if l.strip()]
        try:
            body = json.loads(lines[-1])
        except (IndexError, ValueError):
            entry.update(status='no_answer', exit=done.returncode, stderr=done.stderr[-2000:], seconds=round(time.time() - started, 1))
            self._record(entry)
            raise WorkerError(f'{tool} gave no answer (exit {done.returncode}): {done.stderr[-600:]}')
        self.calls += 1
        runs = body.get('candidates') or [body]
        entry.update(seconds=round(time.time() - started, 1), graph=body.get('graph'),
                     runs=[{'run': r.get('run'), 'status': r.get('status'), 'seed': r.get('seed'), 'seconds': r.get('seconds'),
                            'vram_peak_mib': (r.get('device') or {}).get('vram_peak_mib'), 'replayed': bool(r.get('idempotent_replay')),
                            'outputs': [{'path': o.get('path'), 'sha256': o.get('sha256')} for o in r.get('outputs') or []], 'error': r.get('error')} for r in runs])
        self._record(entry)
        if self.stopping:
            # the stop came while this call was out: what it started is known only now, and is cancelled here
            for r in runs:
                if r.get('run') and r.get('status') not in ('completed', 'failed', 'cancelled'):
                    self.cancel(body.get('graph'), r['run'])
            raise WorkerError(f'stopped: {tool} answered after the stop; what it started was cancelled')
        return body

    def _tool(self, cmd, timeout):
        """One call of the comfy tool, in a session of its own and marked as in flight: a signal sent to the renderer's
        process group does not cut it, and the renderer's stop waits for its answer. A submit cut half way would leave a
        job on the image GPU that no record names."""
        self.calling = True
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env={**os.environ, 'CUDA_VISIBLE_DEVICES': ''}, start_new_session=True)
        finally:
            self.calling = False

    def _record(self, entry):
        with open(self.log, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')

    def describe(self):
        """Which worker this is, for a render's record: the device it is bound to, as it was started."""
        arg = lambda name: self.args[self.args.index(name) + 1] if name in self.args else None
        return {'kind': 'comfy', 'url': arg('--url'), 'device_uuid': arg('--device-uuid'), 'device_host': arg('--device-host'), 'vram_budget_mib': arg('--vram-budget-mib')}

    def capabilities(self):
        return self.call('capabilities', {}, 'what the worker can do now')

    def _put(self, img, name, fill=None):
        path = os.path.join(self.dir, 'inputs', name)
        write(path, np.clip(pad(img, fill), 0, 1), bits=8)
        digest = sha256_file(path)
        final = os.path.join(self.dir, 'inputs', f'{digest[:24]}.png')
        os.replace(path, final)
        return final

    def follow(self, body):
        """Wait for every run a submit answer names (its candidates, or itself) and return the answer with them settled."""
        graph = body.get('graph')
        runs = body.get('candidates') or [body]
        settled = []
        watch = self._watch()
        # every run of the answer is in flight from now, not only the one being waited for: the candidates of one submit
        # are all queued on the worker, and a stop or a deadline has to cancel the ones not reached yet too
        for r in runs:
            if r.get('run') and r.get('status') not in ENDED:
                self.in_flight[r['run']] = graph

        def drop():
            for other in [x.get('run') for x in runs]:
                if self.in_flight.pop(other, None) is not None:
                    self.cancel(graph, other)
        for r in runs:
            run = r.get('run')
            began = time.time()
            if self.on_submit:
                self.on_submit(graph, run)
            deadline = time.time() + self.timeout
            current = r
            while current.get('status') not in ENDED:
                if self.stopping:
                    drop()
                    raise WorkerError(f'stopped: run {run} cancelled')
                if time.time() > deadline:
                    drop()
                    raise WorkerError(f'run {run} did not finish within {self.timeout} s: cancelled')
                time.sleep(self.poll_s)
                current = {**self._quiet('run_status', {'graph': graph, 'run': run, 'previews': 0}), 'run': run}
            self.in_flight.pop(run, None)
            if self.stopping and current.get('status') != 'completed':
                drop()
                raise WorkerError(f'stopped: run {run} {current.get("status")}')
            if current.get('status') == 'completed' and not current.get('idempotent_replay'):
                start, end = stamp(current.get('started')) or began, stamp(current.get('finished')) or time.time()
                if current.get('seconds') is None:
                    current['seconds'] = round(max(end - max(start, began - 1), 0.0), 1)
                if watch and not (current.get('device') or {}).get('vram_peak_mib'):
                    seen = watch.between(max(start, began - 1), end)
                    if seen:
                        current['device'] = {**(current.get('device') or {}), **seen}
            self._record({'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'tool': 'settled', 'graph': graph, 'run': run, 'status': current.get('status'),
                          'seconds': current.get('seconds'), 'vram_peak_mib': (current.get('device') or {}).get('vram_peak_mib'),
                          'replayed': bool(current.get('idempotent_replay')), 'error': current.get('error'),
                          'outputs': [{'path': o.get('path'), 'sha256': o.get('sha256')} for o in current.get('outputs') or []]})
            settled.append(current)
        if body.get('candidates'):
            return {**body, 'candidates': settled}
        return {**settled[0], 'graph': graph}

    def _quiet(self, tool, args):
        done = self._tool([self.python, '-B', self.comfy, *self.args, '--call', tool, json.dumps(args)], 120)
        lines = [l for l in done.stdout.strip().splitlines() if l.strip()]
        try:
            return json.loads(lines[-1])
        except (IndexError, ValueError):
            return {'status': 'submitted', 'note': done.stderr[-300:]}

    def cancel(self, graph, run, reason='frame renderer stopped'):
        answer = self._quiet('run_cancel', {'graph': graph, 'run': run, 'reason': reason})
        self._record({'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'tool': 'run_cancel', 'graph': graph, 'run': run, 'answer': answer})
        return answer

    def stop(self):
        """Cancel whatever is running for this renderer (a signal handler calls it)."""
        self.stopping = True
        for run, graph in list(self.in_flight.items()):
            self.cancel(graph, run)
        if self.watch:
            self.watch.stop()

    def _take(self, body, shape):
        body = self.follow(body)
        runs = body.get('candidates') or [body]
        out = []
        for r in runs:
            if r.get('status') != 'completed' or not r.get('outputs'):
                continue
            path = r['outputs'][0]['path']
            img = read(path, 3)
            out.append((img[:shape[0], :shape[1]].astype('float32'), {'graph': body.get('graph'), 'run': r.get('run'), 'seed': r.get('seed'), 'path': path,
                                                                      'sha256': sha256_file(path), 'seconds': r.get('seconds'),
                                                                      'vram_peak_mib': (r.get('device') or {}).get('vram_peak_mib'),
                                                                      'replayed': bool(r.get('idempotent_replay'))}))
        if not out:
            raise WorkerError(f'no output: {[(r.get("run"), r.get("status"), r.get("error")) for r in runs]}')
        return out

    def edit(self, image, prompt, mask=None, denoise=None, references=(), seed=None, steps=16, key=None, purpose='frame.refine', megapixels=None):
        """image (H, W, 3 in 0-1) changed by the model; mask (H, W bool or 0-1) limits where. Returns (picture, receipt)."""
        args = {'image': self._put(image, 'image.png'), 'prompt': prompt, 'steps': steps, 'name': purpose.replace('.', '-'), 'intent': purpose, 'wait': False}
        if mask is not None:
            m = np.repeat(np.asarray(mask, dtype='float32')[:, :, None], 3, axis=2)
            args['mask'] = self._put(m, 'mask.png', fill=0.0)
        if denoise is not None:
            args['denoise'] = float(denoise)
        if references:
            args['references'] = [str(r) for r in references]
            self._sized(args, megapixels)
        if seed is not None:
            args['seed'] = int(seed)
        if key:
            args['idempotency_key'] = self._key(key)
        return self._take(self.call('edit_image', args, purpose), image.shape)[0]

    def _key(self, key):
        """The worker holds a key to the files it was first used with, and this shot's inputs live in its own folder:
        the same step in another work folder is another job (it was refused: 'used for a different image')."""
        return f'{key}@{hashlib.sha256(self.dir.encode()).hexdigest()[:8]}'

    def _sized(self, args, megapixels):
        megapixels = self.reference_megapixels if megapixels is None else megapixels
        if megapixels is not None:
            args['reference_megapixels'] = float(megapixels)

    def anchor(self, clay, prompt, how='img2img', denoise=0.8, references=(), seed=None, count=1, steps=16, key=None, megapixels=None, purpose='anchor.generate'):
        """An anchor from its clay picture. Returns [(picture, receipt)], one per candidate."""
        if how == 'img2img':
            out = []
            for i in range(count):
                out.append(self.edit(clay, prompt, denoise=denoise, references=references, seed=None if seed is None else seed + i, steps=steps,
                                     key=None if key is None else f'{key}#{i}', purpose=purpose, megapixels=megapixels))
            return out
        if how != 'reference':
            raise ValueError('how is img2img or reference')
        H, W = padded(clay.shape)
        args = {'prompt': prompt, 'references': [self._put(clay, 'clay.png'), *[str(r) for r in references]], 'count': count, 'width': W, 'height': H,
                'steps': steps, 'name': purpose.replace('.', '-'), 'intent': purpose, 'wait': False}
        self._sized(args, megapixels)
        if seed is not None:
            args['seed'] = int(seed)
        if key:
            args['idempotency_key'] = self._key(key)
        return self._take(self.call('keyframes', args, purpose), clay.shape)
