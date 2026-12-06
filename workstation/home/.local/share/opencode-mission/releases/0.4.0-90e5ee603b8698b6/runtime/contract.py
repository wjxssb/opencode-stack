"""What a worker, renderer or tool adapter is to the runtime, whatever stands behind it (2026-11-09, the user: "未来接入
新图像或视频模型时，应主要修改 Adapter 和配置，而不是修改 OpenCode Core"; "不得把'存在 Adapter'当成'模型可以运行'").

An adapter turns one producer (a ComfyUI server, the Blender plugin's jobs, the video job tool, a command line, a remote
service) into this life cycle:

  discover()                     what backends are there, measured now (never from memory)
  capabilities(found)            rows made with capability(): the tasks, inputs and outputs, the model and its
                                 identity, the device, the resources, whether a backend is configured, installed,
                                 able to do it at all, what it costs, whether it can be cancelled and resumed
  health(found)                  can it take a job now; a resource shortage says so apart from a fault
  estimate_resources(c, task)    what this job would need
  validate(c, task)              problems with the task, before anything is submitted
  submit(c, task, key, row)      start it on the row the registry chose; the same key never starts it twice
  status(job) cancel(job) result(job)
  recover(key)                   the job a key started, found again after the caller was lost

The registry, not the adapter, decides the availability state and applies the device policy, checks every output a
result names (it exists and has the hash), and builds the receipt; an adapter that says "succeeded" without its files
ends FAILED / OUTPUT_MISSING. Nothing here keeps tasks: a mission's tasks are the kernel's, a job's record is its
producer's (a ComfyUI run, a video job, a Blender job, a command's run directory).
"""
import hashlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path

VERSION = 'runtime-0.1.0'
RECEIPT_SCHEMA = 'opencode.worker.receipt/1'

# ---- availability: one of these per capability row, with a detail that says which case it is ---------------------------
AVAILABLE = 'AVAILABLE'                # installed, and a real run of this model through this adapter was verified
UNVERIFIED = 'UNVERIFIED'              # installed and reachable; no verified run of this model and adapter version on record
UNCONFIGURED = 'UNCONFIGURED'          # detail ADAPTER_ONLY: no backend configured; BACKEND_MISSING: its model or service is absent
UNSUPPORTED = 'UNSUPPORTED'            # the backend that is there cannot do this (no such input, no such node)
RESOURCE_BLOCKED = 'RESOURCE_BLOCKED'  # detail INSUFFICIENT: not enough memory / the device is busy; POLICY: the device or cost is not allowed
UNHEALTHY = 'UNHEALTHY'                # configured and installed, but it does not answer or its device is not where it must be
USABLE = (AVAILABLE, UNVERIFIED)

# ---- a job's states: the ones the video tool and the mission layer already speak ----------------------------------------
STATES = ('CREATED', 'QUEUED', 'RUNNING', 'VERIFYING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'RECOVERABLE')
ENDED = ('SUCCEEDED', 'FAILED', 'CANCELLED')

CODES = ('BACKEND_UNAVAILABLE', 'INVALID_INPUT', 'RESOURCE_UNAVAILABLE', 'POLICY_REFUSED', 'UNSUPPORTED_TASK', 'PAID_REFUSED', 'TIMEOUT',
         'OUTPUT_MISSING', 'IDEMPOTENCY_CONFLICT', 'NO_SUCH_JOB', 'NO_SUCH_CAPABILITY', 'WORKER_FAILED', 'WORKER_LOST', 'CANCELLED')


# A job's key names the work; a job that ended FAILED or CANCELLED stays on record under its key, so the same work is
# started again under the next key of its series: key, key/retry-1, key/retry-2 ... (the registry's attempt_key picks
# it). Whatever a producer keeps per piece of work (a shot's directory, a package being exported) is named by the
# origin, so a retry continues there instead of starting over.
RETRY = '/retry-'


def retry_key(key, n):
    return key if n <= 0 else f'{origin_of(key)}{RETRY}{n}'


def origin_of(key):
    return str(key).split(RETRY)[0]


class WorkerError(Exception):
    """A refusal or failure with a code a caller can act on; `nothing_started` says no job exists because of this call."""

    def __init__(self, code, message, nothing_started=True, **detail):
        assert code in CODES, code
        super().__init__(f'{code}: {message}')
        self.code, self.message, self.nothing_started, self.detail = code, message, nothing_started, detail

    def as_dict(self):
        return {'code': self.code, 'message': self.message, 'nothing_started': self.nothing_started, **self.detail}


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def sha256_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def write_durable(path, value):
    """A JSON file replaced whole: a reader sees the old one or the new one, also after a crash."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with open(tmp, 'w') as f:
        json.dump(value, f, indent=1, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path


def file_entry(path, role=None, **extra):
    p = Path(path)
    return {**({'role': role} if role else {}), 'path': str(p.resolve()), 'sha256': sha256_file(p), 'bytes': p.stat().st_size, **extra}


def capability(name, *, media, tasks, inputs, outputs, backend=None, model=None, device=None, resources=None, configured=True, installed=True,
               supported=True, reason=None, cancel=True, resume=False, external_service=None, cost='free', fixture=False, requires=(), limits=None,
               note=None):
    """One row of what an adapter can do. `media` is the class the device policy goes by (image, video, audio, geometry,
    cpu); `model` is {'name', 'version', 'identity'}: the identity changes whenever what would run changes, so a
    verification of an older model does not carry over. `configured` False = no backend is set up for it (the adapter
    alone); `installed` False = a backend is set up but its model, nodes or service are not there; `supported` False =
    the backend that is there cannot do it. `reason` says why, in words a person can act on."""
    assert cost in ('free', 'paid', 'fixture'), cost
    return {'capability': name, 'media': media, 'tasks': list(tasks), 'inputs': inputs, 'outputs': outputs, 'backend': backend, 'model': model,
            'device': device, 'resources': resources or {}, 'configured': bool(configured), 'installed': bool(installed), 'supported': bool(supported),
            'reason': reason, 'cancel': bool(cancel), 'resume': bool(resume), 'external_service': external_service, 'cost': cost,
            'fixture': bool(fixture), 'requires': list(requires), 'limits': limits or {}, 'note': note}


class Adapter:
    """The base every adapter extends. `kind`: worker (runs a model or a tool), renderer (turns a scene or frames into
    pictures or video), verifier, tool. `transport`: how it reaches its producer (native, mcp, cli, local, ssh, remote).
    A mock adapter says so: it is for the runtime's own tests and never counts as inference."""
    kind = 'worker'
    transport = 'cli'
    version = '0'
    mock = False

    def __init__(self, id, args, runtime):
        self.id, self.args, self.runtime = id, args or {}, runtime

    def discover(self):
        return {}

    def capabilities(self, found):
        return []

    def health(self, found):
        return {'ok': True}

    def estimate_resources(self, capability, task, found):
        return dict(next((c['resources'] for c in self.capabilities(found) if c['capability'] == capability), {}))

    def validate(self, capability, task, found):
        return []

    def submit(self, capability, task, key, row=None):
        raise WorkerError('UNSUPPORTED_TASK', f'{self.id} takes no jobs')

    def status(self, job):
        raise WorkerError('NO_SUCH_JOB', f'{self.id} has no job {job}')

    def cancel(self, job, reason=''):
        raise WorkerError('NO_SUCH_JOB', f'{self.id} has no job {job}')

    def result(self, job):
        raise WorkerError('NO_SUCH_JOB', f'{self.id} has no job {job}')

    def recover(self, key):
        return None


# ---- a command line as a job --------------------------------------------------------------------------------------------
_CHILDREN = {}   # the commands this process started, kept so they are reaped when they end


def proc_start(pid):
    """A live process's start time (what tells it from a later process with the same pid); None when it is gone. A child
    of this process that has ended is reaped here: a zombie is not a running job."""
    child = _CHILDREN.get(pid)
    if child is not None and child.poll() is not None:
        del _CHILDREN[pid]
        return None
    try:
        with open(f'/proc/{pid}/stat') as f:
            fields = f.read().rsplit(')', 1)[1].split()
        return None if fields[0] in ('Z', 'X') else fields[19]
    except (OSError, IndexError):
        return None


class CommandJobs:
    """Jobs that are one command each, for adapters of command-line producers. A job's directory is named by its key, so
    the key finds it again (recover) and a second submit with the same key and request answers with the first job; with
    another request it is refused. The directory holds run.json (the request, its hash, the command, the child's pid and
    start time), stdout, log.txt (stderr) and `exit`, written by the shell that ran the command, so a job that ended while nobody watched
    is still settled, and a child that vanished without `exit` is FAILED (its process is gone, by pid and start time:
    a recycled pid is not mistaken for it). This is the producer's record for a command, like a ComfyUI run or a
    Blender job is for theirs; tasks and their order stay in the kernel."""

    def __init__(self, root):
        self.root = Path(root)

    def dir(self, job):
        if not job or '/' in job or job.startswith('.'):
            raise WorkerError('NO_SUCH_JOB', f'bad job id {job!r}')
        return self.root / job

    @staticmethod
    def job_of(key):
        return 'run-' + hashlib.sha256(key.encode()).hexdigest()[:20]

    def find(self, key):
        d = self.root / self.job_of(key)
        return d.name if (d / 'run.json').exists() else None

    def start(self, key, request, argv, env=None, cwd=None, extra=None):
        job = self.job_of(key)
        d = self.root / job
        request_sha = sha256_json(request)
        if (d / 'run.json').exists():
            held = json.loads((d / 'run.json').read_text())
            if held['request_sha256'] != request_sha:
                raise WorkerError('IDEMPOTENCY_CONFLICT', f'key {key!r} already started a different request; nothing was started')
            if self.state(job)['state'] != 'CANCELLED':
                return job                                   # the same request under the same key: the first job answers
            # a cancelled job may be started again under its key: as a new run, not one that reads as cancelled when it ends
            (d / 'exit').unlink(missing_ok=True)
            os.replace(d / 'cancelled', d / f'cancelled.{int(time.time() * 1000)}')
        d.mkdir(parents=True, exist_ok=True)
        argv = [str(a) for a in argv]
        # the shell records the exit status itself: the job can end after its submitter is gone
        shell = '"$@" > "$JOB_DIR/stdout"; code=$?; echo $code > "$JOB_DIR/exit.tmp" && mv "$JOB_DIR/exit.tmp" "$JOB_DIR/exit"; exit $code'
        with open(d / 'log.txt', 'a') as log:
            log.write(f'\n$ {" ".join(argv)[:4000]}\n')
            log.flush()
            child = subprocess.Popen(['/bin/sh', '-c', shell, 'job', *argv], stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     env={**os.environ, **(env or {}), 'JOB_DIR': str(d)}, cwd=cwd, start_new_session=True)
        _CHILDREN[child.pid] = child
        write_durable(d / 'run.json', {'job': job, 'key': key, 'request': request, 'request_sha256': request_sha, 'argv': argv, 'pid': child.pid,
                                       'pid_start': proc_start(child.pid), 'started': now(), 'started_s': time.time(), **(extra or {})})
        return job

    def record(self, job):
        path = self.dir(job) / 'run.json'
        if not path.exists():
            raise WorkerError('NO_SUCH_JOB', f'no job {job}')
        return json.loads(path.read_text())

    def alive(self, record):
        return record.get('pid') and proc_start(record['pid']) == record.get('pid_start') and record.get('pid_start') is not None

    def state(self, job):
        d, record = self.dir(job), self.record(job)
        if (d / 'cancelled').exists() and not self.alive(record):
            return {'state': 'CANCELLED', 'reason': (d / 'cancelled').read_text()[:300]}
        if (d / 'exit').exists():
            code = int((d / 'exit').read_text().strip() or 1)
            return {'state': 'SUCCEEDED' if code == 0 else 'FAILED', 'exit': code}
        if self.alive(record):
            return {'state': 'RUNNING', 'seconds': round(time.time() - record['started_s'], 1)}
        # no exit status and no process: it was killed, or the machine went down under it
        return {'state': 'FAILED', 'exit': None, 'lost': True}

    def cancel(self, job, reason='', grace=10.0):
        d, record = self.dir(job), self.record(job)
        if self.state(job)['state'] in ENDED:
            return self.state(job)
        (d / 'cancelled').write_text(reason or 'cancelled')
        if self.alive(record):
            try:
                os.killpg(record['pid'], signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.time() + grace
            while self.alive(record) and time.time() < deadline:
                time.sleep(0.1)
            if self.alive(record):
                try:
                    os.killpg(record['pid'], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        return self.state(job)

    def log_tail(self, job, n=1500):
        text = ''
        for name in ('stdout', 'log.txt'):
            try:
                text += (self.dir(job) / name).read_text(errors='replace')
            except OSError:
                pass
        return text[-n:]

    def answer(self, job):
        """The last line of the command's stdout as JSON (how the worker tools answer a --call), or None."""
        try:
            lines = [l for l in (self.dir(job) / 'stdout').read_text(errors='replace').splitlines() if l.strip()]
            return json.loads(lines[-1])
        except (OSError, IndexError, ValueError):
            return None


def call_tool(argv, tool, args, timeout=120, env=None, codes=None):
    """One `--call TOOL JSON` of a worker tool: its answer, or a WorkerError carrying the tool's own words."""
    try:
        done = subprocess.run([*map(str, argv), '--call', tool, json.dumps(args)], capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, 'CUDA_VISIBLE_DEVICES': '', **(env or {})})
    except subprocess.TimeoutExpired:
        raise WorkerError('TIMEOUT', f'{tool} did not answer within {timeout} s', nothing_started=False)
    lines = [l for l in done.stdout.splitlines() if l.strip()]
    if done.returncode == 0 and lines:
        try:
            return json.loads(lines[-1])
        except ValueError:
            pass
    words = (done.stderr.strip().splitlines() or ['no answer'])[-1][:800]
    words = words.split('ToolError: ', 1)[-1]
    code = next((c for c in CODES if words.startswith(c)), None) or next((c for prefix, c in (codes or {}).items() if words.startswith(prefix)), 'WORKER_FAILED')
    raise WorkerError(code, words.split(': ', 1)[-1] if words.startswith(code) else words, nothing_started=code != 'WORKER_FAILED')
