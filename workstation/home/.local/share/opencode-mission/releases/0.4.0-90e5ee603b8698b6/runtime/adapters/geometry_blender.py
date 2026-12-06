"""Blender as the scene authority, reached as a runtime adapter: the plugin's own job path (ops/geopack_job.mjs → its
JobManager → a headless Blender on the CPU), so there is one way a Geometry Package job runs whether the plugin's
model_job tool, a mission or this adapter starts it.

  geometry.export    {blend, label?, frames?: [first, last], resolution?: [w, h], out?, threads?}   → a Geometry Package
  geometry.validate  {package}                                    → validation/report.json of that package
  geometry.snapshot  {blend, frames?, resolution?}                → scene_snapshot.json (nothing rendered)
  geometry.identify  {blend}                                      → what `identify` would assign: a dry run
  geometry.diff      {from, to}  (snapshots or package dirs)      → opencode.scene-diff/1 (plain python, no Blender)

Execution and quality are separate facts here as in the plugin: a job that ran is SUCCEEDED, and what it found (a
package that fails its validation) is the receipt's verification. Nothing here uses a GPU: the job environment hides
every NVIDIA device, and the package's own receipt records what the process could reach.

identify with save: true writes the .blend it opens. That is refused here: only the plugin (model_job) knows which
file the Blender GUI has open, and a headless save under an open file loses the user's unsaved work.
"""
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from ..contract import Adapter, CommandJobs, WorkerError, capability, file_entry, origin_of, proc_start

KINDS = {'geometry.export': 'export', 'geometry.validate': 'validate', 'geometry.snapshot': 'snapshot', 'geometry.identify': 'identify'}
DIFF = 'geometry.diff'
SPEC_KEYS = {'geometry.export': ('label', 'frames', 'resolution', 'threads', 'preview'), 'geometry.snapshot': ('frames', 'resolution'),
             'geometry.validate': (), 'geometry.identify': ()}
CPU_ENV = {'CUDA_VISIBLE_DEVICES': '', 'NVIDIA_VISIBLE_DEVICES': 'void', 'LIBGL_ALWAYS_SOFTWARE': '1', 'GALLIUM_DRIVER': 'llvmpipe'}
SOURCES = ('source/blender/addon/opencode_blender_bridge/geopack.py', 'source/blender/addon/opencode_blender_bridge/scene_identity.py',
           'source/blender/lib/jobs.mjs', 'ops/geopack_job.mjs', 'ops/scene_diff.py')


class GeometryBlender(Adapter):
    kind, transport, version = 'tool', 'cli', 'geometry-blender-1'
    offers = ('geometry.',)

    def __init__(self, id, args, runtime):
        super().__init__(id, args, runtime)
        self.plugin = Path(args['plugin'])
        self.state = Path(args['state'])
        self.blender = args.get('blender') or str(Path.home() / '.local/bin/blender')
        self.node = args.get('node', 'node')
        self.jobs = CommandJobs(Path(args.get('jobs') or self.state / 'runtime-jobs'))
        self._identity = None

    # ---- what is there ------------------------------------------------------------------------------------------------
    def identity(self):
        """scene_identity.py of the plugin, loaded once: the snapshot reader that checks a snapshot against its hash."""
        if self._identity is None:
            spec = importlib.util.spec_from_file_location('opencode_scene_identity_for_runtime', self.plugin / SOURCES[1])
            self._identity = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self._identity)
        return self._identity

    def discover(self):
        found = {'plugin': str(self.plugin), 'problems': []}
        missing = [s for s in SOURCES if not (self.plugin / s).is_file()]
        if missing:
            found['problems'].append(f'the Blender plugin at {self.plugin} lacks {", ".join(missing)}')
            return found
        digest = hashlib.sha256()
        for s in SOURCES:
            digest.update((self.plugin / s).read_bytes())
        text = (self.plugin / SOURCES[0]).read_text()
        found['geopack'] = next((line.split('"')[1] for line in text.splitlines() if line.startswith('VERSION = "')), None)
        found['schema_version'] = self.identity().SCHEMA_VERSION
        found['reads'] = list(self.identity().SCHEMA_VERSIONS)
        for name, argv in (('blender', [self.blender, '--version']), ('node', [self.node, '--version'])):
            try:
                out = subprocess.run(argv, capture_output=True, text=True, timeout=60, env={**os.environ, **CPU_ENV})
                found[name] = out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else None
            except (OSError, subprocess.TimeoutExpired) as e:
                found[name] = None
                found['problems'].append(f'{argv[0]} does not run ({type(e).__name__})')
            if found[name] is None and not any(argv[0] in p for p in found['problems']):
                found['problems'].append(f'{argv[0]} --version failed')
        digest.update(str(found.get('blender')).encode())
        found['identity'] = digest.hexdigest()[:32]
        return found

    def cpu(self):
        """The job environment: the device registry's CPU worker entry on top of the adapter's own, which already hides
        every GPU. A registry that says otherwise cannot hand a geometry job a GPU."""
        registered = ((self.runtime.devices().get('cpu') or {}).get(self.args.get('cpu_worker', 'frank')) or {}).get('env') or {}
        return {**registered, **CPU_ENV}

    def capabilities(self, found):
        blender = found.get('blender') and found.get('node')
        broken = found.get('error') or '; '.join(found.get('problems') or []) or None
        model = {'name': 'opencode-blender geopack', 'version': found.get('geopack'), 'identity': found.get('identity'),
                 'identity_by': 'the plugin\'s geometry sources and the Blender version', 'blender': found.get('blender'),
                 'schema_version': found.get('schema_version'), 'reads': found.get('reads')} if found.get('identity') else None
        common = dict(media='geometry', backend='blender-headless', model=model, device={'kind': 'cpu', 'worker': self.args.get('cpu_worker', 'frank')},
                      cost='free', cancel=True)
        heavy = {'vram_mib': 0, 'ram_mib': 6144, 'note': 'Blender in a systemd scope, MemoryMax 6G, CPUWeight 20'}

        def row(name, tasks, inputs, outputs, needs_blender=True, resources=None, **more):
            installed = bool(found.get('identity')) and bool(blender or not needs_blender)
            return capability(name, tasks=tasks, inputs=inputs, outputs=outputs, installed=installed or 'error' in found,
                              reason=None if installed else broken, resources=resources or {'vram_mib': 0, 'ram_mib': 2048}, **{**common, **more})
        return [
            row('geometry.export', ['geometry_package'], {'blend': 'a saved .blend', 'label': 'text', 'frames': '[first, last]', 'resolution': '[w, h]'},
                {'package_manifest': 'manifest.json of the package', 'validation_report': 'json', 'scene_snapshot': 'json', 'contact_sheet': 'png'},
                resources=heavy, resume=True, note='an interrupted export continues from its last whole frame under the same key'),
            row('geometry.validate', ['package_validation'], {'package': 'a Geometry Package directory'}, {'validation_report': 'json'}, resources=heavy),
            row('geometry.snapshot', ['scene_snapshot'], {'blend': 'a saved .blend'}, {'scene_snapshot': 'json'}),
            row('geometry.identify', ['object_identity'], {'blend': 'a saved .blend'}, {'identity_plan': 'json'},
                note='a dry run: what identify would assign. Writing the uids into the file is the plugin\'s model_job (it knows the file the GUI has open)'),
            row(DIFF, ['scene_diff'], {'from': 'scene_snapshot.json or a package', 'to': 'scene_snapshot.json or a package'}, {'scene_diff': 'json'},
                needs_blender=False, resources={'vram_mib': 0, 'ram_mib': 256}, backend='python'),
        ]

    def health(self, found):
        # what is missing is said by the rows (not installed); there is no service here that could be down
        return {'ok': True, 'blender': found.get('blender'), 'problems': found.get('problems') or []}

    def validate(self, capability, task, found):
        problems = []
        if capability == DIFF:
            for side in ('from', 'to'):
                p = task.get(side)
                if not p or not Path(p).exists():
                    problems.append(f'{side}: {p} does not exist')
            return problems
        if capability not in KINDS:
            return [f'{capability} is not something this adapter runs']
        if capability == 'geometry.validate':
            root = Path(task.get('package') or '')
            if not (root / 'manifest.json').is_file() or not (root / 'scene.blend').is_file():
                problems.append(f'package: {root} is not a Geometry Package (manifest.json and scene.blend)')
            return problems
        blend = task.get('blend')
        if not blend or not Path(blend).is_file():
            problems.append(f'blend: {blend} does not exist')
        if capability == 'geometry.identify' and task.get('save'):
            problems.append('save is refused here: a headless save under a file the Blender GUI has open loses unsaved work; '
                            'use the Blender plugin\'s model_job (kind identify, save true), which checks that')
        for name, n in (('frames', 2), ('resolution', 2)):
            v = task.get(name)
            if v is not None and not (isinstance(v, list) and len(v) == n and all(isinstance(x, int) and x > 0 for x in v)):
                problems.append(f'{name} must be {n} positive integers')
        return problems

    # ---- jobs ---------------------------------------------------------------------------------------------------------
    def submit(self, capability, task, key, row=None):
        before = self.jobs.find(key)
        d = self.jobs.root / self.jobs.job_of(key)
        if capability == DIFF:
            d.mkdir(parents=True, exist_ok=True)
            argv = [sys.executable, '-B', self.plugin / 'ops' / 'scene_diff.py', task['from'], task['to'], '--out', d / 'scene_diff.json']
            request = {'capability': capability, 'task': {k: task[k] for k in ('from', 'to')}}
            job = self.jobs.start(key, request, argv, env=self.cpu(), extra={'capability': capability, 'out': str(d / 'scene_diff.json')})
            return {'job': job, 'replayed': before is not None}
        spec = {k: task[k] for k in SPEC_KEYS[capability] if task.get(k) is not None}
        target = task['package'] if capability == 'geometry.validate' else task['blend']
        out = None
        if capability == 'geometry.export':
            # the package directory belongs to the key: the same key continues the same export from its last whole frame
            out = str(Path(task.get('out') or self.state / 'packages' / hashlib.sha256(origin_of(key).encode()).hexdigest()[:16]))
            spec.update(out=out, resume=True)
        elif capability == 'geometry.snapshot':
            out = str(d / 'scene_snapshot.json')
            spec['out'] = out
        elif capability == 'geometry.validate':
            out = str(Path(target))
        env = {**self.cpu(), 'OBB_BLENDER': self.blender, 'GEOPACK_WAIT_MS': str(int(self.args.get('wait_s', 7200)) * 1000),
               **({'GEOPACK_SCOPE': '0'} if self.args.get('scope') is False else {})}
        argv = [self.node, self.plugin / 'ops' / 'geopack_job.mjs', self.state, KINDS[capability], target, json.dumps(spec)]
        request = {'capability': capability, 'target': str(target), 'spec': spec}
        job = self.jobs.start(key, request, argv, env=env, extra={'capability': capability, 'out': out, 'target': str(target)})
        return {'job': job, 'replayed': before is not None}

    def lines(self, job):
        """What the waiter printed: {started, unit, dir, pid} when Blender started, the job's record when it ended."""
        try:
            text = (self.jobs.dir(job) / 'stdout').read_text(errors='replace')
        except OSError:
            return []
        rows = []
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        return [r for r in rows if isinstance(r, dict)]

    def beside(self, job, name):
        """A file the Blender job left next to its own log, or None before Blender started."""
        started = next((r for r in self.lines(job) if 'started' in r), None)
        return Path(started['dir']) / name if started else None

    def blender_job(self, job):
        """(unit, pid, pid start time or None) of the Blender this job started, from the plugin's own job record."""
        started = next((r for r in self.lines(job) if 'started' in r), None)
        if not started:
            return None, None, None
        return started.get('unit'), started.get('pid'), proc_start(started['pid']) if started.get('pid') else None

    def stop_blender(self, job):
        """Stop the Blender a job left behind (its waiter was killed before it could). Blender runs detached, in its own
        process group or systemd scope: only that group or that unit is signalled."""
        unit, pid, alive = self.blender_job(job)
        if unit:
            subprocess.run(['systemctl', '--user', 'stop', f'{unit}.scope'], capture_output=True, timeout=30)
            return True
        if pid and alive:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pid, sig)
                except (ProcessLookupError, PermissionError):
                    return True
                deadline = time.time() + 5
                while proc_start(pid) and time.time() < deadline:
                    time.sleep(0.1)
                if not proc_start(pid):
                    return True
        return False

    def status(self, job):
        s = self.jobs.state(job)
        if s['state'] == 'RUNNING':
            progress = self.progress(job)
            if progress:
                s['progress'] = progress
        return s

    def progress(self, job):
        started = next((r for r in self.lines(job) if 'started' in r), None)
        if not started:
            return None
        try:
            with open(Path(started['dir']) / 'log.txt', 'rb') as f:
                f.seek(max(0, os.fstat(f.fileno()).st_size - 1500))
                tail = f.read().decode(errors='replace')
        except OSError:
            return None
        marks = [line.strip() for line in tail.splitlines() if line.startswith(('GEOPACK ', 'OBB_JOB '))]
        return marks[-1][:200] if marks else None

    def cancel(self, job, reason=''):
        s = self.jobs.cancel(job, reason, grace=20)          # SIGTERM: the waiter cancels its Blender job and ends
        self.stop_blender(job)                               # and if the waiter was killed instead, Blender is stopped here
        return s

    def recover(self, key):
        return self.jobs.find(key)

    def result(self, job):
        record, state = self.jobs.record(job), self.jobs.state(job)
        cap, d = record['capability'], self.jobs.dir(job)
        answer = {'state': state['state'], 'capability': cap, 'key': record['key'], 'backend': 'python' if cap == DIFF else 'blender-headless', 'started': record['started'],
                  'producer': {'dir': str(d)}, 'outputs': [], 'measures': {'exit': state.get('exit')}, 'device': {'kind': 'cpu'}}
        done = next((r for r in reversed(self.lines(job)) if 'state' in r and 'kind' in r), None)
        if done:
            answer['producer'].update(blender_job=done.get('id'), seconds=done.get('seconds'))
            answer['seconds'] = done.get('seconds')
        if state['state'] == 'FAILED':
            if state.get('lost'):
                # the waiter is gone without a result: a Blender still running would write a package nobody settles
                stopped = self.stop_blender(job)
                answer['error'] = {'code': 'WORKER_LOST', 'message': 'the job\'s process is gone without an exit status'
                                   + ('; the Blender it left running was stopped' if stopped else '')}
            else:
                why = ((done or {}).get('result') or {}).get('error') or self.jobs.log_tail(job, 600).strip()
                code = 'INVALID_INPUT' if cap == DIFF and state.get('exit') == 2 else 'WORKER_FAILED'
                answer['error'] = {'code': code, 'message': str(why)[:1500] or 'the job failed without a message'}
            return answer
        if state['state'] != 'SUCCEEDED':
            return answer
        if cap == DIFF:
            out = Path(record['out'])
            diff = json.loads(out.read_text())
            answer['inputs'] = [file_entry(p, side) for side, p in record['request']['task'].items() if Path(p).is_file()]
            answer['outputs'] = [file_entry(out, 'scene_diff')]
            stale = diff.get('invalidates') or {}
            appearance = stale.get('appearance') or {}
            verdicts = [v.get('action') if isinstance(v, dict) else v for v in appearance.values()] if isinstance(appearance, dict) else []
            answer['measures'].update(changed_objects=len(diff.get('objects') or {}), added=len(diff.get('added') or []), removed=len(diff.get('removed') or []),
                                      renamed=len(diff.get('renamed') or []), rekeyed=len(diff.get('rekeyed') or []), camera=diff.get('camera'),
                                      lights=diff.get('lights'), world=diff.get('world'), partial=diff.get('partial'),
                                      package_channels=(stale.get('package') or {}).get('channels'),
                                      appearance={v: verdicts.count(v) for v in sorted(set(map(str, verdicts)))})
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent', 'means': 'both snapshots matched their own hashes before they were compared',
                                      'checks': [{'check': 'both inputs read and hash-checked', 'pass': True}]}
            return answer
        result = (done or {}).get('result') or {}
        if cap == 'geometry.export' or cap == 'geometry.validate':
            root = Path(record['out'])
            manifest = json.loads((root / 'manifest.json').read_text())
            answer['package'] = str(root)
            # the report as this job wrote it, kept with the job: the package's own copy is rewritten by the next validation
            kept = d / 'validation_report.json'
            if not kept.exists():
                mine = self.beside(job, 'geopack.json') if cap == 'geometry.validate' else None
                shutil.copyfile(mine if mine and mine.is_file() else root / 'validation' / 'report.json', d / 'validation_report.tmp')
                os.replace(d / 'validation_report.tmp', kept)
            report = json.loads(kept.read_text())
            answer['outputs'] = [file_entry(kept, 'validation_report', package=str(root))]
            if cap == 'geometry.export':
                receipt = json.loads((root / 'receipts' / 'export.json').read_text())
                answer['outputs'][:0] = [file_entry(root / 'manifest.json', 'package_manifest', package=str(root))]
                for role, rel in (('scene_snapshot', 'scene_snapshot.json'), ('contact_sheet', (manifest.get('previews') or {}).get('contact_sheet')),
                                  ('export_receipt', 'receipts/export.json')):
                    if rel and (root / rel).is_file():
                        answer['outputs'].append(file_entry(root / rel, role))
                answer['inputs'] = [file_entry(record['target'], 'scene')]
                answer['seconds'] = receipt.get('seconds', answer.get('seconds'))
                answer['device'] = {'kind': 'cpu', **(receipt.get('cpu_only') or {})}
                answer['measures'].update(frames=manifest.get('frames'), resolution=manifest.get('resolution'), stages=receipt.get('stages'),
                                          resumed=receipt.get('resumed'), schema_version=manifest.get('schema_version'))
            failed = report.get('failed') or []
            whole = bool(report.get('pass')) and bool((report.get('coverage') or {}).get('complete', True))
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if whole else 'mismatch',
                                      'means': 'the package was read back and checked against the scene it was made from',
                                      'checks': [{'check': c.get('check') or c.get('name'), 'pass': bool(c.get('pass'))} for c in report.get('checks') or []][:60],
                                      'failed': failed, 'coverage': report.get('coverage')}
            answer['measures'].update(validation={'pass': bool(report.get('pass')), 'failed': failed, 'checks': len(report.get('checks') or [])})
            return answer
        if cap == 'geometry.snapshot':
            out = Path(record['out'])
            try:
                snapshot, ok, why = self.identity().load(str(out)), True, None
            except (OSError, ValueError, KeyError) as e:
                snapshot, ok, why = {}, False, f'{type(e).__name__}: {e}'
            answer['inputs'] = [file_entry(record['target'], 'scene')]
            answer['outputs'] = [file_entry(out, 'scene_snapshot')]
            answer['measures'].update(snapshot_sha256=snapshot.get('snapshot_sha256'), objects=len(snapshot.get('objects') or []),
                                      partial=snapshot.get('partial'), schema=snapshot.get('schema'), recipe=snapshot.get('recipe'))
            answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if ok else 'mismatch', 'means': 'the snapshot was read back against its own hash',
                                      'checks': [{'check': 'snapshot_sha256 matches its content', 'pass': ok, **({'detail': why} if why else {})}]}
            return answer
        # identify, a dry run: the plan is the job's own receipt beside its log
        plan = self.beside(job, 'geopack.json')
        if plan and plan.is_file():
            result = json.loads(plan.read_text())
        else:
            plan = d / 'identity_plan.json'
            plan.write_text(json.dumps(result, indent=1))
        answer['inputs'] = [file_entry(record['target'], 'scene')]
        answer['outputs'] = [file_entry(plan, 'identity_plan')]
        unchanged = (result.get('sha256') or {}).get('before') == (result.get('sha256') or {}).get('after') and not result.get('saved')
        count = lambda v: len(v) if isinstance(v, list) else v  # noqa: E731
        answer['measures'].update(kept=count(result.get('kept')), would_assign=count(result.get('assigned')), skipped=count(result.get('skipped')),
                                  dry_run=result.get('dry_run'))
        answer['verification'] = {'kind': 'tool_measured', 'state': 'consistent' if unchanged else 'mismatch', 'means': 'the file\'s hash before and after the job',
                                  'checks': [{'check': 'the .blend was not written', 'pass': bool(unchanged)}]}
        return answer


ADAPTER = GeometryBlender
