#!/usr/bin/env python3
"""Missions of the multimodal runtime, kept in the cwk kernel ledger: no task store of their own (2026-11-09, the user:
"不允许再维护第二套彼此独立的日志、状态或任务数据库").

  mission.py run SPEC.json [--key KEY] [--socket kernel.sock] [--config CONFIG.json]   create the workflow and its tasks, run them
  mission.py resume WORKFLOW                                                           run what is left of one
  mission.py status WORKFLOW                                                           goal, state, progress, last valid step, what is next
  mission.py cancel WORKFLOW [--reason TEXT]                                           stop it: the running step is interrupted, the rest ended

A mission is a cwk workflow; its steps are cwk tasks with dependencies (the DAG), claimed under the kernel's fenced
leases by this worker's actor. The lifecycle the runtime speaks maps onto cwk's:
  CREATED=PENDING  QUEUED=READY  RUNNING=RUNNING  VERIFYING=a verify task running  SUCCEEDED=DONE  FAILED=FAILED
  CANCELLED=CANCELLED  RECOVERABLE=ORPHANED, or READY again after the worker was lost (idempotent steps)

Four records, each with one job (2026-11-09, the user: "Trace、Checkpoint、Memory、Receipt 四者边界清晰"):
  trace       the kernel ledger's task.* events: every state change, who, when. The authority on what state a step is in.
  result      one JSON object per finished step (opencode.mission.result/1), whole in <state>/<workflow>/<key>/result.json
              and in the ledger when it fits (cut down to a valid summary naming the file and its sha256 when it does
              not): execution and quality apart, outputs with sha256, inputs, tool / model / device, the producers' own
              receipts (the evidence that something really ran), timings.
  checkpoint  <state>/<workflow>/checkpoint.json: goal, state, each task's spec and where its result is, the history of
              this mission's runs. Rewritten after every step. It decides nothing the ledger can still answer; it is
              what lets a mission be read after the ledger's event window (the last 1000 task events of every workflow)
              has moved past it, and what an agent with no memory of the conversation reads first.
  memory      not kept here: appearance memory and engineering memory cite a mission by workflow, task and output hash.

Recovery rules (2026-11-09, the user: "不要让 Agent 依赖当前聊天上下文作为唯一状态来源"):
- a producer call carries an idempotency key made of the workflow and the step's key (a re-created step has a new key,
  name@n), so a step run again after a crash replays what its producer already did instead of doing it twice;
- before anything is recovered, and before a step uses another's result, the files a finished step made are checked
  against the hashes in its result; a step whose files are gone or changed is made again with everything after it, once;
- a failed quality gate re-creates only the step it blames and what follows, once; both bounds are kept in the tasks'
  specs, so they hold across resumes;
- a step whose worker was lost is retried while its attempts allow, then ended for good; a mission that cannot finish
  ends its remaining steps explicitly and says why (FAILED is recorded as such; the kernel can only close a workflow
  as DONE or CANCELLED);
- one process runs a mission at a time (a lock on its folder); a step that writes a shared asset names it (`writes`)
  and holds the kernel's claim on it while it runs: another actor holding it means BLOCKED, a revoked claim or an
  interrupt of this actor (a person taking over) means INTERRUPTED; both leave the mission open for `resume`.

Producers are reached through the runtime's worker registry (runtime/, the config's `workers`): a step asks for a
capability, the registry picks the adapter and device, and the receipt it writes is the step's evidence. The step
worker `capability` runs any capability a registry row offers, so a new model, tool or device is a row in workers.json
and a step in a mission's spec; nothing here names a model, a ComfyUI node or a GPU. A step that asks for something no
backend can do ends at once with the registry's reason (BACKEND_UNAVAILABLE, UNSUPPORTED_TASK ...) and no job.

A Blender scene's self-correction (scene_loop.py: gate, diagnose, reflect, repair, verify, commit, with bounds) is a
mission too: `scene.open`, one `scene.stage` per stage, and `verify.scene`, the external verifier on the final file.
The loop's state lives in the mission's folder; a stage waits there for a Reflection and a Repair plan (scene_mcp.py
hands them in), so killing this process loses nothing: `resume` continues from the last committed step. What the loop
cannot repair within its bounds ends the mission FAILED with `NEEDS_PERSON: …` and the evidence.

The worker is a cwk driver like the kernel's own driver-sim: hello, subscribe, heartbeat every 5 s, progress while a
step runs, probes answered, outbox acknowledged. `status` and `cancel` connect as an operator and touch no actor.
"""
import argparse, fcntl, hashlib, json, os, shutil, signal, socket, subprocess, sys, threading, time, uuid
from pathlib import Path

VERSION = 'mission-0.4.0'
RESULT_SCHEMA = 'opencode.mission.result/1'
CHECKPOINT_SCHEMA = 'opencode.mission.checkpoint/1'
STATUS_SCHEMA = 'opencode.mission.status/1'
HERE = Path(__file__).resolve().parent
TARGETED_RETRIES = 1                # a failed gate re-creates the step it blames this many times
INTEGRITY_RETRIES = 1               # a finished step whose files are gone or changed is made again this many times
KERNEL_RESULT_CHARS = 48000         # a larger result goes to the ledger cut down; the whole one is in its file
EVENT_WINDOW = 1000                 # the kernel's events query answers at most this many, across all workflows
ENDED = ('DONE', 'CANCELLED')
# failures another attempt cannot change: the task is failed for good at once instead of being run again
FINAL_CODES = {'UNKNOWN_WORKER', 'INVALID_INPUT', 'BACKEND_UNAVAILABLE', 'UNSUPPORTED_TASK', 'POLICY_REFUSED', 'PAID_REFUSED',
               'NO_SUCH_CAPABILITY', 'RESOURCE_UNAVAILABLE', 'DEPENDENCY_INVALID', 'IDEMPOTENCY_CONFLICT', 'CANCELLED'}
HEADER = ('schema', 'task', 'key', 'worker', 'mission', 'attempt', 'generation', 'runtime', 'started', 'ended', 'seconds', 'execution',
          'error_code', 'result_file', 'result_sha256', 'idempotency_key')


class KernelError(RuntimeError):
    def __init__(self, code, message, detail=None):
        super().__init__(f'{code}: {message}')
        self.code, self.detail = code, detail or {}


class StepError(RuntimeError):
    """A step's failure with a code a caller can act on (TIMEOUT, UNKNOWN_WORKER, BACKEND_UNAVAILABLE, ...)."""

    def __init__(self, code, message):
        super().__init__(f'{code}: {message}')
        self.code = code


class Interrupted(Exception):
    pass


# ---- the kernel connection ----------------------------------------------------------------------------------------------
class Kernel:
    """One driver connection to cwkd over kernel.sock (NDJSON requests, responses and pushes)."""

    def __init__(self, path, driver, on_interrupt=None, role='driver'):
        self.path, self.driver = path, driver
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.lock, self.pending, self.next_id = threading.Lock(), {}, 1
        self.busy, self.actors, self.closed = False, set(), False
        self.on_interrupt = on_interrupt or (lambda item: None)
        threading.Thread(target=self.read, daemon=True).start()
        self.hello = self.request('hello', {'protocol': 1, 'role': role, 'driver': driver, 'runtime': 'sim', 'pid': os.getpid(),
                                            'procStart': proc_start(), 'host': socket.gethostname(), 'spawns': []})
        if role == 'driver':
            self.request('subscribe')
            threading.Thread(target=self.beat, daemon=True).start()

    def read(self):
        buf = b''
        while not self.closed:
            try:
                chunk = self.sock.recv(1 << 16)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if 'push' in frame:
                    threading.Thread(target=self.on_push, args=(frame,), daemon=True).start()
                elif 'id' in frame:
                    with self.lock:
                        slot = self.pending.pop(frame['id'], None)
                    if slot:
                        slot['frame'] = frame
                        slot['event'].set()
        with self.lock:
            for slot in self.pending.values():
                slot['event'].set()

    def request(self, method, params=None, timeout=30):
        with self.lock:
            rid = self.next_id
            self.next_id += 1
            slot = self.pending[rid] = {'event': threading.Event()}
            self.sock.sendall((json.dumps({'id': rid, 'method': method, **({'params': params} if params is not None else {})}) + '\n').encode())
        if not slot['event'].wait(timeout) or 'frame' not in slot:
            raise KernelError('TIMEOUT', f'{method} got no answer')
        frame = slot['frame']
        if not frame.get('ok'):
            error = frame.get('error') or {}
            raise KernelError(error.get('code', 'ERROR'), error.get('message', ''), error.get('data'))
        return frame.get('result')

    def command(self, cmd, command_id=None):
        return self.request('command', {'cmd': cmd, 'commandId': command_id or f'op1:{uuid.uuid4()}'})

    def query(self, what, **params):
        return self.request('query', {'what': what, **params})

    def beat(self):
        while not self.closed:
            time.sleep(5)
            try:
                self.request('heartbeat', timeout=10)
            except (KernelError, OSError):
                pass

    def progress(self, actor):
        try:
            self.request('progress', {'events': [{'actor': actor, 'kind': 'progress'}]}, timeout=10)
        except (KernelError, OSError):
            pass

    def on_push(self, frame):
        if frame.get('push') != 'outbox':
            return
        item = frame.get('item') or {}
        try:
            if item.get('op') == 'probe':
                self.request('probe_result', {'item': item['id'], 'active': self.busy, 'detail': f'multimodal worker {VERSION}'})
                return
            if item.get('op') == 'interrupt':
                self.on_interrupt(item)
            self.command({'op': 'outbox.ack', 'driver': self.driver, 'item': item['id'], 'result': {'admitted': True}}, f'outbox-ack:{item["id"]}')
        except (KernelError, OSError):
            pass

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


def proc_start():
    try:
        with open(f'/proc/{os.getpid()}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return str(int(time.time()))


# ---- helpers -------------------------------------------------------------------------------------------------------------
def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def write_durable(path, text):
    """The whole file or the old one: written beside it, flushed to disk, renamed over it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with open(tmp, 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def output(path, role, **extra):
    p = Path(path)
    return {'role': role, 'path': str(p), 'sha256': sha256_file(p), 'bytes': p.stat().st_size, **extra}


def last_json(text, prefix=''):
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if prefix and line.startswith(prefix):
            return json.loads(line[len(prefix):])
        if not prefix and line.startswith('{'):
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise RuntimeError(f'no JSON answer in: {text[-800:]}')


def ledger_text(result, limit=KERNEL_RESULT_CHARS):
    """A result as the ledger holds it: whole when it fits, otherwise a summary that is still one valid JSON object (who,
    when, how it ended, the gate's verdict, the first outputs with their hashes) and says what it left out; the whole
    result is the file it names. Never a cut string: 0.1.0 sliced the text at 60000 characters, and a large result
    (many frames) became unreadable JSON that every later step and view choked on."""
    text = json.dumps(result)
    if len(text) <= limit:
        return text
    cut = {k: result[k] for k in HEADER if k in result}
    gate = result.get('quality')
    if isinstance(gate, dict):
        cut['quality'] = {'pass': gate.get('pass'), 'blame': gate.get('blame'), 'failed': list(gate.get('failed') or [])[:20]}
    outputs = result.get('outputs') or []
    cut['outputs'] = [{k: o[k] for k in ('role', 'path', 'sha256', 'bytes', 'files') if k in o} for o in outputs[:32]]
    if result.get('error'):
        cut['error'] = str(result['error'])[:2000]
    cut['compact'] = {'chars': len(text), 'left_out': sorted(set(result) - set(cut)), 'outputs': len(outputs),
                      'whole': 'result_file' if result.get('result_file') else 'not kept'}
    text = json.dumps(cut)
    if len(text) > limit:
        cut['outputs'] = cut['outputs'][:4]
        text = json.dumps(cut)
    return text


def whole_result(text=None, file=None, sha=None):
    """(the whole result, None) or (None, why not). The ledger's text when it is whole; otherwise the result file, taken
    only if it still has the hash the ledger (or the checkpoint) recorded for it."""
    obj = None
    if text:
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
    if isinstance(obj, dict) and 'compact' not in obj:
        return obj, None
    file = file or (obj or {}).get('result_file')
    sha = sha or (obj or {}).get('result_sha256')
    if not file or not sha:
        return None, 'RESULT_UNAVAILABLE: the ledger holds only a summary and names no result file'
    try:
        if sha256_file(file) != sha:
            return None, f'RESULT_CHANGED: {file} is not the file the ledger recorded'
        return {**json.loads(Path(file).read_text()), 'result_file': str(file), 'result_sha256': sha}, None
    except OSError:
        return None, f'RESULT_MISSING: {file} is gone'
    except ValueError:
        return None, f'RESULT_UNAVAILABLE: {file} is not JSON'


class Step:
    """What a worker function gets: its args, its dependencies' results, a place for files, and a way to run a producer
    that can be stopped when the kernel interrupts the task."""

    def __init__(self, mission, task, args, deps):
        self.mission, self.task, self.args, self.deps = mission, task, args, deps
        self.dir = mission.dir / task['key']
        self.dir.mkdir(parents=True, exist_ok=True)
        # the producer's idempotency key: the same for every attempt of this step (a step re-run after its worker was
        # lost replays what the producer already did), new for a re-created step (its key carries the generation, @n)
        self.key = f'{mission.workflow}:{task["key"]}'
        self.generation = int((task.get('spec') or {}).get('generation', 0))
        limit = (task.get('spec') or {}).get('timeout_s')
        self.deadline = time.time() + float(limit) if limit else None

    def dep(self, key):
        found = self.deps.get(key)
        if not found:
            raise StepError('DEPENDENCY_INVALID', f'dependency {key} has no result')
        return found

    def left(self, timeout):
        """`timeout`, or what is left of the step's own time limit (spec timeout_s) when that is less."""
        if self.deadline is None:
            return timeout
        left = self.deadline - time.time()
        if left <= 0:
            raise StepError('TIMEOUT', f'the step used up its {self.task["spec"]["timeout_s"]} s')
        return min(timeout, left)

    def run(self, argv, timeout=3600, env=None, check=True):
        """A producer as a child process, stopped if the task is cancelled; its output saved next to the step."""
        timeout = self.left(timeout)
        if self.mission.interrupted.is_set():
            raise Interrupted(self.mission.interrupt_reason or 'the task was cancelled')
        log = self.dir / f'{Path(argv[1] if len(argv) > 1 else argv[0]).name}.log'
        with open(log, 'a') as out:
            out.write(f'\n$ {" ".join(map(str, argv))[:2000]}\n')
            out.flush()
            process = subprocess.Popen([str(a) for a in argv], stdout=subprocess.PIPE, stderr=out, text=True,
                                       env={**os.environ, **(env or {})}, start_new_session=True)
            self.mission.child = process
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate()
                raise StepError('TIMEOUT', f'{Path(str(argv[0])).name} did not finish in {round(timeout)} s and was stopped')
            finally:
                self.mission.child = None
            out.write(stdout[-20000:])
        if self.mission.interrupted.is_set():
            raise Interrupted(self.mission.interrupt_reason or 'the task was cancelled while its producer ran')
        if check and process.returncode != 0:
            raise RuntimeError(f'{Path(str(argv[0])).name} exit {process.returncode}: {stdout[-600:]}')
        return stdout


# ---- the worker registry: every producer behind one contract -----------------------------------------------------------
_REGISTRY = {}


def registry(cfg):
    """The worker registry the config names; loaded once (its adapters are discovered when a row is asked for)."""
    path = cfg.get('workers')
    if not path:
        raise StepError('BACKEND_UNAVAILABLE', 'the mission config names no worker registry (workers): no capability can be asked for')
    if path not in _REGISTRY:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))       # the runtime package lies beside this file
        from runtime.registry import Registry
        _REGISTRY[path] = Registry(path)
    return _REGISTRY[path]


def perform(step, cfg, capability, task, timeout=3600, **where):
    """One capability as this step: the receipt of its job. The job's key is the step's, so a step taken up again after
    its worker was lost waits for the job already running instead of starting another, and one whose job ended failed
    or cancelled starts the next of its series (key/retry-n; the producer keeps the work's place by the first key).
    A refusal (no backend, not supported, policy, an invalid task) starts nothing and is the step's error as it stands."""
    from runtime.contract import WorkerError
    reg = registry(cfg)
    if step.mission.interrupted.is_set():
        raise Interrupted(step.mission.interrupt_reason or 'the task was cancelled')
    try:
        row = reg.choose(capability, **where)
        attempt = reg.attempt_key(step.key, adapter=row['adapter'])
        receipt = reg.run(capability, task, attempt['key'], timeout=step.left(timeout), poll_s=float(cfg.get('poll_s', 2)), stop=step.mission.interrupted,
                          **{**where, 'adapter': row['adapter'], 'backend': row['backend']})
    except WorkerError as error:
        raise StepError(error.code, error.message)
    if receipt['state'] == 'CANCELLED' and step.mission.interrupted.is_set():
        raise Interrupted(step.mission.interrupt_reason or 'the task was cancelled while its job ran')
    if receipt['state'] != 'SUCCEEDED':
        error = receipt.get('error') or {}
        raise StepError(error.get('code') or ('CANCELLED' if receipt['state'] == 'CANCELLED' else 'WORKER_FAILED'),
                        f'{capability} job {receipt.get("run")} {receipt["state"]}: {error.get("message") or "cancelled at its producer"}'[:1500])
    return {**receipt, 'attempt_key': attempt['key']}


def body_of(receipt, publish=()):
    """A step's result from a receipt: what was made, by what, on what, and where the evidence is."""
    by = receipt['adapter']
    unreal = bool(by.get('mock') or by.get('fixture'))
    return {'outputs': [{**o, **({'publish': True} if o.get('role') in publish else {})} for o in receipt['outputs']],
            'inputs': receipt.get('inputs') or [], 'capability': receipt['capability'],
            'tool': {'name': by['id'], 'version': by['version'], 'kind': by['kind'], 'transport': by['transport'], 'backend': receipt.get('backend')},
            'model': receipt.get('model'), 'device': receipt.get('device'),
            'receipts': {'runtime': receipt['receipt'], 'runtime_sha256': receipt['receipt_sha256'], 'run': receipt['run'], 'producer': receipt.get('producer')},
            'verification': receipt.get('verification'), 'measures': receipt.get('measures') or {}, 'seconds_producer': receipt.get('seconds'),
            'idempotency_key': receipt['attempt_key'], 'availability': receipt.get('availability'), 'replayed': bool(receipt.get('replayed')),
            'real_inference': False if unreal else None,
            **({'label': receipt.get('label'), 'mock': bool(by.get('mock')), 'fixture': bool(by.get('fixture'))} if unreal else {})}


def resolve(value, step):
    """A capability step's task with what earlier steps made put in: {"$dep": key, "output": role} is that output's path
    ("get": another field of it), {"$dep": key, "outputs": role} every such path, {"$dep": key, "field": "a.b"} a field
    of the result."""
    if isinstance(value, list):
        return [resolve(v, step) for v in value]
    if not isinstance(value, dict):
        return value
    if '$dep' not in value:
        return {k: resolve(v, step) for k, v in value.items()}
    made = step.dep(value['$dep'])
    if 'output' in value or 'outputs' in value:
        role = value.get('output') or value['outputs']
        found = [o.get(value.get('get', 'path')) for o in made.get('outputs') or [] if o.get('role') == role]
        if not found or any(f is None for f in found):
            raise StepError('DEPENDENCY_INVALID', f'{value["$dep"]} made no {role} output' + (f' with {value["get"]}' if value.get('get') else ''))
        return found if 'outputs' in value else found[0]
    at = made
    for name in str(value.get('field', '')).split('.'):
        if not name:
            continue
        if not isinstance(at, dict) or name not in at:
            raise StepError('DEPENDENCY_INVALID', f'{value["$dep"]} has no {value["field"]} in its result')
        at = at[name]
    return at


def w_capability(step, cfg):
    """Any capability a registry row offers, as a step. args: capability and task (or alternatives: several
    {capability, adapter, backend, task} in order of preference; the first that can run now is taken and the result
    says which and why not the others), adapter / backend to pin one, publish: the output roles that are deliverables,
    allow_mock / allow_fixture: a run that stands for a pipeline test, never for a model."""
    from runtime.contract import WorkerError
    args = step.args
    ways = args.get('alternatives') or [{k: args[k] for k in ('capability', 'adapter', 'backend', 'task') if k in args}]
    allow = {'allow_mock': bool(args.get('allow_mock')), 'allow_fixture': bool(args.get('allow_fixture'))}
    route = None
    if not ways or not all(isinstance(w, dict) and w.get('capability') for w in ways):
        raise StepError('INVALID_INPUT', 'a capability step names a capability, or alternatives that each name one')
    if len(ways) > 1:
        try:
            route = registry(cfg).route(ways, **allow)
        except WorkerError as error:
            raise StepError(error.code, error.message)
    way = ways[route['chosen']] if route else ways[0]
    where = {k: way[k] for k in ('adapter', 'backend') if way.get(k)}
    receipt = perform(step, cfg, way['capability'], resolve(way.get('task', args.get('task') or {}), step),
                      timeout=float(args.get('timeout_s', 3600)), **where, **allow)
    return {**body_of(receipt, publish=args.get('publish') or ()), **({'route': route} if route else {})}


def w_verify_receipt(step, cfg):
    """The gate after a capability step: what its producer measured, read from the receipt file itself (which must still
    be the one the step recorded). A mock or fixture run can pass as a pipeline, and the gate says that is all it is."""
    made = step.dep(step.args['of'])
    held = made.get('receipts') or {}
    path, problems, receipt = held.get('runtime'), [], {}
    if not path or not Path(path).is_file():
        problems.append(f'{step.args["of"]} has no runtime receipt on disk')
    elif sha256_file(path) != held.get('runtime_sha256'):
        problems.append(f'the receipt {path} is not the one {step.args["of"]} recorded')
    else:
        receipt = json.loads(Path(path).read_text())
    verification = receipt.get('verification') or {}
    accept = step.args.get('accept') or ['consistent']
    ok = not problems and receipt.get('state') == 'SUCCEEDED' and verification.get('state') in accept
    unreal = bool((receipt.get('adapter') or {}).get('mock') or (receipt.get('adapter') or {}).get('fixture'))
    gate = {'pass': ok, 'blame': None if ok else step.args.get('blame', receipt.get('capability') or 'worker'), 'verification': verification.get('state'),
            'accepts': accept, 'means': verification.get('means'), 'failed': [c for c in verification.get('checks') or [] if not c.get('pass')][:20],
            'problems': problems, 'scope': 'pipeline only (mock or fixture: nothing a model made)' if unreal else 'producer output',
            'note': receipt.get('label')}
    return {'quality': gate, 'checked': path}


# ---- workers: each calls a real producer and returns its part of the result ---------------------------------------------
def cpu_env():
    return {'CUDA_VISIBLE_DEVICES': '', 'NVIDIA_VISIBLE_DEVICES': 'void', 'LIBGL_ALWAYS_SOFTWARE': '1', 'GALLIUM_DRIVER': 'llvmpipe'}


def w_blender_scene(step, cfg):
    out = step.dir / 'scene.blend'
    if not out.exists():
        step.run([cfg['blender'], '-b', '--factory-startup', '--python', Path(cfg['plugin']) / 'ops' / 'geopack_scene.py', '--', '--out', out,
                  '--frames', step.args.get('frames', 72), '--size', *step.args.get('size', [1280, 720])], timeout=600, env=cpu_env())
    return {'outputs': [output(out, 'scene', publish=True)], 'tool': {'name': 'blender', 'script': 'ops/geopack_scene.py'}}


def w_blender_export(step, cfg):
    blend = next(o['path'] for o in step.dep(step.args['scene'])['outputs'] if o['role'] == 'scene')
    # the package directory belongs to this step's key at the geometry adapter: a re-run after a crash resumes the same
    # export from its last whole frame
    receipt = perform(step, cfg, 'geometry.export', {'blend': blend, 'label': step.args.get('label') or step.mission.workflow}, timeout=7200)
    made = {o['role']: o for o in receipt['outputs']}
    measures, checked = receipt.get('measures') or {}, (receipt.get('measures') or {}).get('validation') or {}
    return {**body_of(receipt, publish=('package_manifest', 'validation_report', 'contact_sheet')),
            'quality': {'pass': checked.get('pass'), 'failed': checked.get('failed'), 'checks': checked.get('checks'), 'report': made['validation_report']['path']},
            'package': made['package_manifest']['package'], 'frames': measures.get('frames'), 'resolution': measures.get('resolution'),
            'stages': measures.get('stages')}


def w_verify_geometry(step, cfg):
    exported = step.dep(step.args['package'])
    report = json.loads(Path(exported['quality']['report']).read_text())
    gate = {'pass': bool(report['pass'] and report['coverage']['complete']), 'failed': report['failed'], 'coverage': report['coverage'],
            'blame': None if report['pass'] else 'blender_geometry'}
    return {'quality': gate, 'checked': exported['package']}


def adapter(step, cfg, package, out, spec):
    if out.exists():
        shutil.rmtree(out)
    answer = last_json(step.run([cfg['adapter_python'], '-I', Path(cfg['plugin']) / 'source/blender/addon/opencode_blender_bridge/control_adapter.py',
                                 package, out, json.dumps(spec)], timeout=1800, env=cpu_env()), 'CONTROL_ADAPTER ')
    if not answer.get('ok'):
        raise RuntimeError(f'control adapter: {answer.get("error")}')
    return json.loads((out / 'adapter_receipt.json').read_text())


def w_image_keyframes(step, cfg):
    package = step.dep(step.args['package'])['package']
    frame = int(step.args['frame'])
    ref = adapter(step, cfg, package, step.dir / 'reference', {'frame_list': [frame], 'channels': ['clay', 'edges']})
    task = {'prompt': step.args['prompt'], 'references': [str(step.dir / 'reference' / 'clay' / '0000.png')], 'count': step.args.get('count', 2),
            'seed': int(step.args.get('seed', 1)) + 1000 * step.generation, 'width': ref['geometry']['size'][0], 'height': ref['geometry']['size'][1],
            'steps': step.args.get('steps', 16)}
    receipt = perform(step, cfg, 'image.keyframes', task, timeout=3600)
    body = body_of(receipt)
    return {**body, 'outputs': [{**o, 'role': 'keyframe_candidate'} for o in body['outputs']],
            'inputs': [output(step.dir / 'reference' / 'clay' / '0000.png', 'reference', frame=frame)],
            'reference_edges': str(step.dir / 'reference' / 'edges' / '0000.png'), 'frame': frame, 'seeds': body['measures'].get('seeds')}


def w_verify_keyframe(step, cfg):
    made = step.dep(step.args['keyframes'])
    checks = []
    for o in made['outputs']:
        answer = json.loads(step.run(['python3', HERE / 'visual_checks.py', 'geometry', o['path'], made['reference_edges']]).strip().splitlines()[-1])
        checks.append({**answer, 'run': o.get('run'), 'seed': o.get('seed'), 'sha256': o['sha256']})
    best = max(checks, key=lambda c: c['lift'])
    chosen = step.dir / f'keyframe-f{made["frame"]:04d}.png'
    shutil.copyfile(best['image'], chosen)
    gate = {'pass': bool(best['keeps_structure']), 'rule': best['rule'], 'chosen': {'run': best['run'], 'seed': best['seed'], 'lift': best['lift'],
                                                                                     'recall': best['recall'], 'chance_recall': best['chance_recall']},
            'blame': None if best['keeps_structure'] else 'image_keyframe',
            'categories': {'hard_technical': 'size and file checked', 'geometry_consistency': 'measured: edge alignment against the package',
                           'visual_semantic': 'not measured here: a vision review (comfy run_verdict with a fresh reviewer) judges people and objects'}}
    return {'quality': gate, 'checks': checks, 'outputs': [output(chosen, 'keyframe', publish=True, original=best['image'], run=best['run'])]}


def w_video_render(step, cfg):
    package = step.dep(step.args['package'])['package']
    keyframe = next(o['path'] for o in step.dep(step.args['keyframe'])['outputs'] if o['role'] == 'keyframe')
    task = {'package': package, 'keyframes': [keyframe], 'controls': step.args.get('controls', ['depth_control']), 'prompt': step.args.get('prompt', ''),
            'intent': step.task['subject'], 'allow_missing': step.args.get('allow_missing', False)}
    if step.args.get('mask_instances'):
        task['mask_instances'] = step.args['mask_instances']
    # a fixture backend stands for a pipeline test only, and only when the step says so (allow_fixture)
    receipt = perform(step, cfg, step.args.get('capability', 'video.image_to_video'), task, timeout=3 * 3600,
                      allow_fixture=bool(step.args.get('allow_fixture')), **({'backend': step.args['backend']} if step.args.get('backend') else {}))
    body = body_of(receipt)
    made, producer = receipt['outputs'][0], receipt.get('producer') or {}
    video = Path(made['path'])
    local = step.dir / f'video{video.suffix}'
    shutil.copyfile(video, local)
    return {**body, 'outputs': [output(local, 'video', publish=True, original=str(video), fixture=body.get('fixture', False))],
            'inputs': [output(keyframe, 'keyframe')], 'video_job': producer.get('job'), 'plan': body['measures'], 'probe': made.get('probe'),
            'control_inputs': str(Path(producer['home']) / 'inputs' / producer['job']), 'fixture': body.get('fixture', False)}


def w_verify_video(step, cfg):
    made = step.dep(step.args['video'])
    package = step.dep(step.args['package'])['package']
    video = next(o['path'] for o in made['outputs'] if o['role'] == 'video')
    plan = made['plan']
    edges = adapter(step, cfg, package, step.dir / 'edges', {'resolution': plan['resolution'], 'fps': plan['fps'], 'channels': ['edges'],
                                                             **({'frames': plan['frames']} if plan.get('frames') else {})})
    run = lambda *a: json.loads(step.run(['python3', HERE / 'visual_checks.py', *a]).strip().splitlines()[-1])
    temporal = run('temporal', video, Path(made['control_inputs']) / 'depth.mp4')
    geometry = run('video_geometry', video, step.dir / 'edges' / 'edges')
    probe = made.get('probe') or {}
    hard = {'frames': probe.get('frames'), 'expected_frames': plan.get('frame_count'), 'size': [probe.get('width'), probe.get('height')],
            'expected_size': plan.get('resolution')}
    ok_hard = hard['frames'] == hard['expected_frames'] and hard['size'] == list(hard['expected_size'])
    ok_temporal = temporal['change_ratio_median'] <= 3.0 and not temporal['jumps_at_frames']
    ok_geometry = bool(geometry['keeps_structure'])
    fixture = bool(made.get('fixture'))
    labelled = (not fixture) or str(made.get('label') or '').startswith('FIXTURE')
    # A fixture is not a model: what it can be judged on is the pipeline (frames, size, its label, traced inputs). Its
    # motion and geometry are measured and kept, not judged; the 2026-11-09 fixture (one still keyframe over the depth)
    # is the gate's own negative control: the walking figure never moves, and the geometry check says so.
    judged = ok_hard and labelled and (fixture or (ok_temporal and ok_geometry))
    blame = None if judged else ('post_processing' if not ok_hard or not labelled else 'video_model')
    gate = {'pass': judged, 'blame': blame, 'fixture': fixture, 'scope': 'pipeline only (fixture: no real video inference)' if fixture else 'model output',
            'note': made.get('label') if fixture else None,
            'categories': {'hard_technical': {'pass': ok_hard, 'labelled': labelled, **hard},
                           'temporal_consistency': {'pass': ok_temporal, 'judged': not fixture, **temporal},
                           'geometry_consistency': {'pass': ok_geometry, 'judged': not fixture, **geometry},
                           'visual_semantic': 'not measured: needs a vision review of the frames (people, objects, appearance)',
                           'human_confirmation': ['whether the result meets the shot\'s intent']}}
    return {'quality': gate, 'edges_for': edges['frames']['source'][:4] + ['...'], 'checked': video}


WORKERS = {'blender.scene': w_blender_scene, 'blender.export': w_blender_export, 'verify.geometry': w_verify_geometry,
           'image.keyframes': w_image_keyframes, 'verify.keyframe': w_verify_keyframe, 'video.render': w_video_render,
           'verify.video': w_verify_video, 'capability': w_capability, 'verify.receipt': w_verify_receipt}
# the self-correction loop of a Blender scene (scene_loop.py): scene.open, scene.stage, verify.scene. Its steps see this
# module under its own name whether it runs as a script or is imported.
sys.modules.setdefault('mission', sys.modules[__name__])
sys.path.insert(0, str(HERE))
from scene_loop import MISSION_WORKERS  # noqa: E402
WORKERS.update(MISSION_WORKERS)


# ---- Files ledger: deliverables with lineage -----------------------------------------------------------------------------
def publish(cfg, mission, task, out, inputs_art):
    """Copy a deliverable into the mission's folder of the work package and register it with the Files ledger, its
    inputs related; the runtime original stays where its producer keeps it, named in the provenance."""
    if not cfg.get('publish_root'):
        return None
    dest_dir = Path(cfg['publish_root']) / mission.workflow / task['key']
    tmp_dir = Path(cfg['scratch_root']) / mission.workflow / task['key']
    tmp_dir.mkdir(parents=True, exist_ok=True)
    name = Path(out['path']).name
    scratch = tmp_dir / name
    shutil.copyfile(out['path'], scratch)
    provenance = tmp_dir / f'{name}.provenance.json'
    provenance.write_text(json.dumps({'generator': f'opencode multimodal runtime {VERSION} ({task["worker"]})', 'mission': mission.workflow,
                                      'task': task['id'], 'task_key': task['key'], 'role': out['role'], 'source': out.get('original') or out['path'],
                                      'sha256': out['sha256'], 'fixture': out.get('fixture'), 'kernel': 'cwk'}))
    # who did this, for the Files ledger's own record of the operation: the mission's actor, workflow, step and task
    env = {**os.environ, **({'HOME': cfg['files_home']} if cfg.get('files_home') else {}),
           'OPENCODE_WORKSPACE_AGENT': mission.actor, 'OPENCODE_WORKSPACE_SESSION': mission.workflow,
           'OPENCODE_WORKSPACE_CALL': f'{mission.workflow}:{task["key"]}', 'OPENCODE_WORKSPACE_TASK': task['id']}
    base = [cfg.get('files_tool', 'opencode-files'), *(['--home', cfg['files_home']] if cfg.get('files_home') else []), '--json']
    done = subprocess.run(base + ['--operation-id', f'{mission.workflow}:{task["key"]}:{name}', 'register', str(dest_dir / name), '--from', str(scratch),
                                  '--class', 'generated', '--provenance', str(provenance)], capture_output=True, text=True, env=env, timeout=120)
    answer = json.loads(done.stdout or '{}')
    if answer.get('status') != 'COMMITTED':
        return {'error': (answer.get('reason') or done.stderr)[:300]}
    art, revision = answer['artifacts'][0]['artifact_id'], answer['artifacts'][0].get('revision', 1)
    made = {'artifact_id': art, 'path': str(dest_dir / name)}
    sources = list(dict.fromkeys(inputs_art))
    if sources:
        # every input in ONE relate: relate replaces the artifact's input list (0.1.0 sent one call per input, each
        # expecting the next revision, and only the last input stayed on the record)
        flags = [x for source in sources for x in ('--input', source)]
        done = subprocess.run(base + ['--operation-id', f'{mission.workflow}:{task["key"]}:{name}:relate', 'relate', art, *flags, '--expect', str(revision)],
                              capture_output=True, text=True, env=env, timeout=120)
        try:
            related = json.loads(done.stdout or '{}')
        except ValueError:
            related = {}
        if done.returncode == 0 and related.get('status') == 'COMMITTED':
            made['inputs'] = sources
        else:
            made['relate_error'] = (related.get('reason') or done.stderr or done.stdout)[:300]
    return made


def rekey(value, rename, top=True):
    """A step's args with the keys of re-created steps: a top-level string naming one, and every {"$dep": key} below."""
    if isinstance(value, dict):
        return {k: (rename.get(v, v) if isinstance(v, str) and (top or k == '$dep') else rekey(v, rename, False)) for k, v in value.items()}
    if isinstance(value, list):
        return [rekey(v, rename, False) for v in value]
    return value


# ---- the mission ---------------------------------------------------------------------------------------------------------
class Mission:
    def __init__(self, kernel, actor, cfg, workflow=None):
        self.kernel, self.actor, self.cfg, self.workflow = kernel, actor, cfg, workflow
        self.interrupted, self.interrupt_reason = threading.Event(), None
        self.stopping, self.stop_reason = threading.Event(), None
        self.child = None
        self.dir = None
        self.lock = None
        self.history = []
        self.hashes = {}
        if workflow:
            self.attach()

    def attach(self, make=False):
        self.dir = Path(self.cfg.get('state_root') or (HERE / 'state')) / self.workflow
        if make:
            self.dir.mkdir(parents=True, exist_ok=True)

    def interrupt(self, item):
        payload = (item or {}).get('payload') or item or {}
        self.interrupt_reason = f'{payload.get("reason") or "interrupted"}' + (f' (by {payload["by"]})' if payload.get('by') else '')
        self.interrupted.set()
        child = self.child
        if child and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    # ---- one process per mission ----------------------------------------------------------------------------------------
    def take_lock(self):
        """None when this process now runs the mission, otherwise who does. The lock dies with its process."""
        f = open(self.dir / 'lock', 'a+')
        for attempt in range(4):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.15)                     # a status query looks at the lock for an instant
        else:
            f.seek(0)
            holder = f.read().strip()
            f.close()
            return holder or 'another process'
        f.seek(0)
        f.truncate()
        f.write(f'pid {os.getpid()}')
        f.flush()
        self.lock = f
        return None

    def runner(self):
        """Who runs this mission right now, or None."""
        if self.lock:
            return f'pid {os.getpid()}'
        try:
            with open(self.dir / 'lock') as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)      # only looks: nothing is written, nothing is kept
                    return None
                except OSError:
                    return f.read().strip() or 'another process'
        except (OSError, TypeError):
            return None

    # ---- the checkpoint ---------------------------------------------------------------------------------------------------
    def checkpoint(self):
        try:
            cp = json.loads((self.dir / 'checkpoint.json').read_text())
            return cp if cp.get('schema') == CHECKPOINT_SCHEMA and cp.get('workflow') == self.workflow else {}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def save_checkpoint(self, **fields):
        if not self.dir or not self.dir.is_dir():
            return
        everything = self.every_task()
        hidden = {t['spec'].get('supersedes') for t in everything}
        current = [t for t in everything if t['id'] not in hidden]
        cp = self.checkpoint() or {'schema': CHECKPOINT_SCHEMA, 'workflow': self.workflow, 'created': now()}
        cp.update(fields)
        cp.update(runtime=VERSION, updated=now(), actor=self.actor if self.actor != 'user' else cp.get('actor'),
                  progress={'done': sum(t['status'] == 'DONE' for t in current), 'total': len(current)},
                  tasks={t['id']: {'key': t['key'], 'subject': t.get('subject'), 'worker': t['spec'].get('worker'), 'spec': t['spec'], 'deps': t.get('deps') or [],
                                   'effect': t.get('effect'), 'maxAttempts': t.get('maxAttempts'), 'status': t['status'], 'attempts': t.get('attempts') or 0,
                                   'result_file': t.get('result_file'), 'result_sha256': t.get('result_sha256'), 'superseded': t['id'] in hidden}
                         for t in everything},
                  log=self.history[-500:])
        write_durable(self.dir / 'checkpoint.json', json.dumps(cp, indent=1))

    # ---- the tasks, from the ledger ---------------------------------------------------------------------------------------
    def every_task(self):
        """This workflow's tasks: replayed from the ledger's task events (the status view lists only tasks still in play)
        and overlaid with the live view. The events query answers the last EVENT_WINDOW task events of ALL workflows, so
        an older mission's events fall out of it; what the checkpoint recorded (each task's spec, where its result is)
        is the base the events are replayed onto. Without either, the answer is an error, never a shorter list."""
        cp = self.checkpoint()
        state = {}
        for tid, c in (cp.get('tasks') or {}).items():
            state[tid] = {'id': tid, 'subject': c.get('subject'), 'workflow': self.workflow, 'deps': list(c.get('deps') or []), 'effect': c.get('effect'),
                          'maxAttempts': c.get('maxAttempts'), 'status': c.get('status'), 'attempts': c.get('attempts') or 0, 'epoch': 0, 'owner': None,
                          'result': None, 'error': None, 'spec': json.dumps(c.get('spec') or {}), 'result_file': c.get('result_file'),
                          'result_sha256': c.get('result_sha256'), 'recorded': 'checkpoint'}
        events = sorted(self.kernel.query('events', limit=EVENT_WINDOW, type='task.'), key=lambda e: e['seq'])
        full = len(events) >= EVENT_WINDOW
        for e in events:
            ev = e['event']
            if ev['type'] == 'task.created':
                if ev['task'].get('workflow') == self.workflow:
                    state[ev['task']['id']] = {**ev['task'], 'attempts': 0, 'epoch': 0, 'result': None, 'error': None, 'recorded': 'ledger'}
                continue
            t = state.get(ev.get('task'))
            if t is None:
                continue
            if ev['type'] == 'task.status':
                t['status'] = ev['status']
            elif ev['type'] == 'task.claimed':
                # a task taken from the checkpoint already counts the attempts made before it was written
                t.update(status='RUNNING', owner=ev.get('actor'), epoch=ev.get('epoch', t['epoch']), attempts=t['attempts'] + (t['recorded'] == 'ledger'))
            elif ev['type'] == 'task.completed':
                t.update(status='DONE', result=ev.get('result'))
            elif ev['type'] == 'task.failed':
                t.update(status=ev.get('status', 'FAILED'), error=ev.get('error'))
        live = {t['id']: t for t in self.kernel.query('status', scope='global')['tasks']}
        unknown = sorted(i for i, t in live.items() if t.get('workflow') == self.workflow and i not in state)
        if unknown or (full and not cp.get('tasks') and not self.window_reaches_back(events)):
            raise KernelError('EVENT_WINDOW_EXCEEDED', f'the ledger answers only its last {EVENT_WINDOW} task events and {self.workflow} began before them'
                              + (f' (tasks {", ".join(unknown[:6])} are in play but their creation is not in the answer)' if unknown else '')
                              + f'; its checkpoint ({self.dir / "checkpoint.json" if self.dir else "no state folder given"}) is needed to read it and is not there')
        out = []
        for t in state.values():
            if t['id'] in live:
                t.update({k: live[t['id']][k] for k in ('status', 'owner', 'epoch', 'attempts') if k in live[t['id']]})
            spec = json.loads(t.get('spec') or '{}')
            t = {**t, 'spec': spec, 'key': spec.get('key', t['id'])}
            if t.get('result'):
                try:
                    held = json.loads(t['result'])
                    t.update(result_file=held.get('result_file') or t.get('result_file'), result_sha256=held.get('result_sha256') or t.get('result_sha256'))
                except ValueError:
                    pass
            if t['id'] not in live and t['status'] not in ENDED:
                # not in play, so DONE or CANCELLED, and the event that said which is no longer in the answer. A step
                # is completed only after its result file is written, so: that file, whole and naming this task, or
                # the step was cancelled.
                found, _ = self.result_file_of(t)
                t.update(status='DONE' if found else 'CANCELLED', status_from='its result file' if found else 'absent from the tasks in play')
            if t['status'] == 'DONE' and not t.get('result'):
                found, problem = self.result_file_of(t)
                t.update(result=json.dumps(found) if found else None, result_problem=problem)
            out.append(t)
        return sorted(out, key=lambda t: int(t['id'].split('_')[-1]) if t['id'].split('_')[-1].isdigit() else 0)

    def window_reaches_back(self, events):
        """Whether a full answer still begins before this workflow did (then nothing of it is missing)."""
        made = [e for e in self.kernel.query('events', limit=EVENT_WINDOW, type='workflow.created') if e['event']['workflow']['id'] == self.workflow]
        return bool(made and events and events[0]['seq'] < made[0]['seq'])

    def result_file_of(self, t):
        """(result, None) from the step's result file when the ledger's own copy is out of reach: the file the checkpoint
        recorded with its hash, or the step's result.json when it names this very task and says it ended well."""
        if t.get('result_file') and t.get('result_sha256'):
            return whole_result(None, t['result_file'], t['result_sha256'])
        try:
            path = self.dir / t['key'] / 'result.json'
            found = json.loads(path.read_text())
        except (OSError, ValueError, TypeError):
            return None, 'RESULT_UNAVAILABLE: no result file'
        if found.get('task') != t['id'] or found.get('execution') != 'ok':
            return None, 'RESULT_UNAVAILABLE: the result file is another task\'s'
        return {**found, 'result_file': str(path), 'result_sha256': sha256_file(path)}, None

    def tasks(self):
        """The tasks that count: a re-created step hides the one it supersedes."""
        everything = self.every_task()
        hidden = {t['spec'].get('supersedes') for t in everything}
        return [t for t in everything if t['id'] not in hidden]

    def observe(self, busy):
        self.kernel.busy = busy
        self.kernel.command({'op': 'actor.observe', 'by': self.actor, 'observed': 'busy' if busy else 'idle', 'reason': 'mission step'})

    def result_of(self, t):
        return whole_result(t.get('result'), t.get('result_file'), t.get('result_sha256'))[0]

    def results(self, tasks=None):
        out = {}
        for t in tasks or self.tasks():
            if t['status'] == 'DONE':
                found = self.result_of(t)
                if found:
                    out[t['key']] = found
        return out

    def live(self, task_id):
        # task.claim answers the epoch after its own claim event already raised it (one too high; kernel 0.8.4): the
        # lease's epoch is the one the kernel's state holds
        return next((t for t in self.kernel.query('status', scope='global')['tasks'] if t['id'] == task_id), None)

    # ---- integrity: what a finished step made is still what its result says -----------------------------------------------
    def invalid(self, t):
        result, problem = whole_result(t.get('result'), t.get('result_file'), t.get('result_sha256'))
        if problem:
            return [problem]
        found = []
        for o in result.get('outputs') or []:
            path, sha = o.get('path'), o.get('sha256')
            if not path or not sha:
                continue
            try:
                st = os.stat(path)
            except OSError:
                found.append(f'OUTPUT_MISSING: {path} ({o.get("role")}) is gone')
                continue
            seen = self.hashes.get(path)
            if not seen or seen[0] != (st.st_mtime_ns, st.st_size):
                seen = self.hashes[path] = ((st.st_mtime_ns, st.st_size), sha256_file(path))
            if seen[1] != sha:
                found.append(f'OUTPUT_CHANGED: {path} ({o.get("role")}) is not the file the step made')
        return found

    def problems(self, tasks):
        return {t['key']: p for t in tasks if t['status'] == 'DONE' for p in [self.invalid(t)] if p}

    def repair(self, candidates, note):
        """None when every candidate's files stand; 'again' after one was re-created with what follows it (look again);
        otherwise why the mission cannot go on."""
        for t in candidates:
            problems = self.invalid(t)
            if not problems:
                continue
            used = int((t['spec'].get('retries') or {}).get('integrity', 0))
            if used >= INTEGRITY_RETRIES:
                return f'{t["key"]}: {problems[0]}; it was already made again {used} time(s), so the mission stops instead of repeating it'
            n, made = self.next_generation(t, 'integrity')
            note({'task': t['key'], 'invalid': problems[:5], 'made_again': n, 'recreated': made})
            self.save_checkpoint()
            return 'again'
        return None

    # ---- shared assets ---------------------------------------------------------------------------------------------------
    def acquire(self, t):
        """The kernel's claims on the paths this step writes: the list held, or who is in the way."""
        held = []
        for path in t['spec'].get('writes') or []:
            try:
                answer = self.kernel.command({'op': 'claim.acquire', 'by': self.actor, 'kind': 'path', 'value': str(path)})
                held.append({'claim': answer['claim'], 'path': str(path)})
            except KernelError as error:
                self.release(held)
                if error.code != 'CLAIM_CONFLICT':
                    raise
                return {'task': t['key'], 'path': str(path), 'holder': error.detail.get('holder') or 'another actor'}
        return held

    def release(self, held):
        for h in held or []:
            try:
                self.kernel.command({'op': 'claim.release', 'by': self.actor, 'claim': h['claim']})
            except KernelError:
                pass

    def revoked(self, held):
        try:
            mine = {c['id'] for c in self.kernel.query('status', scope='global')['claims'] if c['actor'] == self.actor}
        except (KernelError, OSError):
            return []
        return [h['path'] for h in held if h['claim'] not in mine]

    # ---- one step ---------------------------------------------------------------------------------------------------------
    def keep(self, task, result, name):
        """The whole result in the step's folder, written before the ledger hears of it; returned with the file and its hash."""
        path = self.dir / task['key'] / name
        write_durable(path, json.dumps(result, indent=1))
        return {**result, 'result_file': str(path), 'result_sha256': sha256_file(path)}

    def step(self, task, tasks, held=()):
        spec = task['spec']
        worker = spec.get('worker')
        self.kernel.command({'op': 'task.claim', 'by': self.actor, 'task': task['id']})
        lease = self.live(task['id'])
        epoch, attempt = lease['epoch'], lease['attempts']
        self.observe(True)
        started = time.time()
        stop = threading.Event()

        def beat():
            n = 0
            while not stop.wait(5):
                n += 1
                if n % 4 == 0:
                    self.kernel.progress(self.actor)
                if held and not self.interrupted.is_set():
                    gone = self.revoked(held)
                    if gone:
                        self.interrupt({'payload': {'reason': f'the claim on {", ".join(gone)} was revoked: that asset was taken over'}})
        threading.Thread(target=beat, daemon=True).start()
        task = {**task, 'worker': worker, 'attempts': attempt}
        base = {'schema': RESULT_SCHEMA, 'task': task['id'], 'key': task['key'], 'worker': worker, 'mission': self.workflow, 'attempt': attempt,
                'generation': spec.get('generation', 0), 'runtime': VERSION, 'started': now()}
        try:
            if worker not in WORKERS:
                raise StepError('UNKNOWN_WORKER', f'no worker is registered as {worker!r}')
            body = WORKERS[worker](Step(self, task, spec.get('args', {}), self.results(tasks)), self.cfg)
            body = {'execution': 'ok', **body}
            art_inputs = [i['artifact_id'] for d in (task.get('deps') or []) for i in self.published_of(d, tasks)]
            for o in body.get('outputs', []):
                if o.pop('publish', False):
                    o['files'] = publish(self.cfg, self, task, o, art_inputs)
            result = {**base, **body, 'ended': now(), 'seconds': round(time.time() - started, 1)}
            gate = body.get('quality') or {}
            if gate.get('pass') is False and worker.startswith('verify.'):
                failure = self.keep(task, {**result, 'error_code': 'GATE_FAILED', 'error': f'quality gate failed; blames {gate.get("blame")}'}, 'failure.json')
                self.kernel.command({'op': 'task.fail', 'by': self.actor, 'task': task['id'], 'epoch': epoch, 'retry': False, 'error': ledger_text(failure)})
                return 'gate_failed', result
            kept = self.keep(task, result, 'result.json')
            try:
                self.kernel.command({'op': 'task.complete', 'by': self.actor, 'task': task['id'], 'epoch': epoch, 'result': ledger_text(kept)})
            except KernelError as error:
                # the lease went while the producer finished (cancelled, or taken): this is not the task's ending
                os.replace(kept['result_file'], Path(kept['result_file']).with_name('result.not-accepted.json'))
                raise Interrupted(f'the task ended before its result was accepted ({error.code})')
            return 'done', kept
        except Interrupted as error:
            lease = self.live(task['id'])
            if lease and lease['status'] == 'RUNNING' and lease.get('owner') == self.actor:
                # interrupted, not cancelled: the step is still this actor's, and can be taken up again
                return 'interrupted', {**base, 'execution': 'interrupted', 'error': str(error), 'ended': now()}
            return 'cancelled', {**base, 'execution': 'cancelled', 'error': str(error), 'ended': now()}
        except Exception as error:
            code = getattr(error, 'code', None) or 'WORKER_FAILED'
            failure = self.keep(task, {**base, 'execution': 'error', 'error_code': code, 'error': f'{type(error).__name__}: {error}'[:2000], 'ended': now()}, 'failure.json')
            try:
                self.kernel.command({'op': 'task.fail', 'by': self.actor, 'task': task['id'], 'epoch': epoch, 'error': ledger_text(failure),
                                     **({'retry': False} if code in FINAL_CODES else {})})
            except KernelError:
                pass
            return 'failed', failure
        finally:
            stop.set()
            self.interrupted.clear()
            self.release(held)
            self.observe(False)

    def published_of(self, task_id, tasks):
        t = next((x for x in tasks if x['id'] == task_id), None)
        result = (self.result_of(t) if t else None) or {}
        return [o['files'] for o in result.get('outputs', []) if isinstance(o.get('files'), dict) and o['files'].get('artifact_id')]

    # ---- the run ----------------------------------------------------------------------------------------------------------
    def run(self):
        """Claim and run READY tasks until none is left; see the recovery rules at the top. Returns the end state, why,
        and this run's log; the checkpoint keeps the log of every run."""
        log = []
        before = self.checkpoint()
        self.history = list(before.get('log') or [])

        def note(entry):
            log.append(entry)
            self.history.append({'at': now(), **entry})
        if before.get('closed_as'):
            # ended and closed by an earlier run: nothing is run again; what it left is checked and reported
            problems = self.problems(self.tasks())
            note({'already': before.get('state'), 'outputs_intact': not problems, **({'problems': problems} if problems else {})})
            self.save_checkpoint()
            return before.get('state'), before.get('why'), log
        self.save_checkpoint(state='RUNNING', why=None)
        state = why = None
        checked, blocked_since = False, None
        while state is None:
            if self.stopping.is_set():
                state, why = 'INTERRUPTED', self.stop_reason
                break
            tasks = self.tasks()
            if not checked:
                # before anything is recovered: every finished step's files are still what its result says
                verdict = self.repair([t for t in tasks if t['status'] == 'DONE'], note)
                if verdict == 'again':
                    continue
                if verdict:
                    state, why = 'FAILED', verdict
                    break
                checked = True
            if tasks and all(t['status'] in ENDED for t in tasks):
                state = 'DONE' if all(t['status'] == 'DONE' for t in tasks) else 'CANCELLED'
                why = None if state == 'DONE' else 'its steps were cancelled'
                break
            orphaned = [t for t in tasks if t['status'] == 'ORPHANED']
            for t in orphaned:
                budget = int(t.get('maxAttempts') or 2)
                if (t.get('attempts') or 0) < budget:
                    self.kernel.command({'op': 'task.retry', 'by': self.actor, 'task': t['id']})
                    note({'task': t['key'], 'recovered': 'ORPHANED after its worker was lost: retried; its producer key replays'})
                else:
                    reason = f'retry budget spent: its worker was lost in attempt {t.get("attempts")} of {budget}'
                    self.kernel.command({'op': 'task.cancel', 'by': self.actor, 'task': t['id'], 'reason': reason})
                    note({'task': t['key'], 'terminated': reason})
                    state, why = 'FAILED', f'{t["key"]}: {reason}'
            if state:
                break
            if orphaned:
                continue
            # a step RUNNING under this actor that this process is not running: a previous process of this worker died
            # in it, and this one took the actor over before the kernel noticed; claim answers already, its producer
            # key replays
            ready = [t for t in tasks if t['status'] == 'READY' or (t['status'] == 'RUNNING' and t.get('owner') == self.actor)]
            if not ready:
                status = {t['id']: t['status'] for t in tasks}
                promotable = [t for t in tasks if t['status'] == 'PENDING' and all(status.get(d, 'DONE') == 'DONE' for d in t['deps'])]
                if any(t['status'] == 'RUNNING' for t in tasks) or promotable:
                    time.sleep(0.5)                  # another lease is still running, or the kernel has yet to promote
                    continue
                failed = [t for t in tasks if t['status'] == 'FAILED']
                state = 'FAILED'                     # nothing can run: a step failed for good, or its dependents are blocked
                why = '; '.join(f'{t["key"]} failed: {self.error_of(t)}' for t in failed) or 'no step can run and none is running'
                break
            task = held = busy = None
            for t in ready:
                got = self.acquire(t)
                if isinstance(got, list):
                    task, held = t, got
                    break
                busy = got
            if task is None:
                blocked_since = blocked_since or time.time()
                if time.time() - blocked_since >= float(self.cfg.get('claim_wait_s', 30)):
                    state, why = 'BLOCKED', f'ASSET_BUSY: {busy["path"]} is held by {busy["holder"]}; step {busy["task"]} waits for it'
                    note({'task': busy['task'], 'blocked': why})
                    break
                self.kernel.progress(self.actor)
                time.sleep(1)
                continue
            blocked_since = None
            verdict = self.repair([t for t in tasks if t['id'] in task['deps'] and t['status'] == 'DONE'], note)
            if verdict:
                self.release(held)
                if verdict != 'again':
                    state, why = 'FAILED', verdict
                continue
            outcome, result = self.step(task, tasks, held)
            note({'task': task['key'], 'outcome': outcome, **({'blame': (result.get('quality') or {}).get('blame')} if outcome == 'gate_failed' else {}),
                  **({'error': result.get('error')} if outcome in ('failed', 'interrupted', 'cancelled') else {})})
            self.save_checkpoint()
            if outcome == 'gate_failed' and (result.get('quality') or {}).get('needs_person'):
                # a gate that says what is left is for a person: nothing is made again; the mission ends with the evidence
                waits = (result.get('quality') or {})['needs_person']
                state = 'FAILED'
                why = 'NEEDS_PERSON: ' + '; '.join(f'{w.get("node")} ({w.get("why")})' for w in waits[:8]) + f' — evidence in {task["key"]}'
                note({'needs_person': waits[:8], 'gate': task['key']})
            elif outcome == 'gate_failed':
                blamed = self.blamed_step(task, self.tasks())
                used = int((blamed['spec'].get('retries') or {}).get('gate', 0)) if blamed else 0
                if blamed and used < TARGETED_RETRIES:
                    n, made = self.next_generation(blamed, 'gate')
                    note({'targeted_retry': n, 'because': task['key'], 'blamed': blamed['key'], 'recreated': made})
                    self.save_checkpoint()
                    continue
                state = 'FAILED'
                why = (f'the gate {task["key"]} failed again after {used} targeted retry of {blamed["key"].split("@")[0]}' if blamed
                       else f'the gate {task["key"]} failed and blames no step of this mission')
            elif outcome == 'cancelled':
                state, why = 'CANCELLED', result.get('error')
            elif outcome == 'interrupted':
                state, why = 'INTERRUPTED', result.get('error')
        self.end(state, why, note)
        return state, why, log

    def error_of(self, t):
        try:
            held = json.loads(t.get('error') or '{}')
            return f'{held.get("error_code") or ""} {held.get("error") or t.get("error")}'.strip()[:300]
        except ValueError:
            return str(t.get('error'))[:300]

    def end(self, state, why, note=lambda entry: None):
        """Record how the run ended. DONE, FAILED and CANCELLED are endings: the steps that can no longer run are ended
        one by one with the reason, and the workflow is closed (the kernel knows only DONE and CANCELLED; FAILED is in
        the checkpoint and in the tasks). INTERRUPTED and BLOCKED leave everything open for resume."""
        closed = None
        if state in ('FAILED', 'CANCELLED'):
            ended = []
            for t in self.tasks():
                if t['status'] in ('PENDING', 'READY', 'ORPHANED', 'BLOCKED'):
                    try:
                        self.kernel.command({'op': 'task.cancel', 'by': self.actor, 'task': t['id'], 'reason': f'the mission {state.lower()}: {why}'[:500]})
                        ended.append(t['key'])
                    except KernelError:
                        pass
            if ended:
                note({'ended_without_running': ended, 'because': f'the mission {state.lower()}'})
        if state in ('DONE', 'FAILED', 'CANCELLED'):
            closed = 'DONE' if state == 'DONE' else 'CANCELLED'
            try:
                self.kernel.command({'op': 'workflow.close', 'by': self.actor, 'workflow': self.workflow, 'status': closed})
            except KernelError as error:
                note({'workflow_close': f'{error}'})
        self.save_checkpoint(state=state, why=why, closed_as=closed, ended=now() if closed else None)

    def blamed_step(self, gate, tasks):
        """The step that made what a failed gate checked: named in its args (keyframes, video, package or of)."""
        args = gate['spec'].get('args', {})
        target = args.get('blames') or args.get('keyframes') or args.get('video') or args.get('package') or args.get('of')
        return next((t for t in tasks if t['key'] == target), None)

    def next_generation(self, blamed, kind):
        """The blamed step and every task after it, again as the next generation, each naming the task it supersedes;
        the originals that can no longer run are cancelled. The ledger keeps both, so the retry is on the record. The
        blamed step's spec counts what it was re-created for (`retries`: gate, integrity), which is what bounds it."""
        everything = self.every_task()
        hidden = {t['spec'].get('supersedes') for t in everything}
        tasks = [t for t in everything if t['id'] not in hidden]
        n = max(int(t['spec'].get('generation', 0)) for t in everything) + 1
        by_id = {t['id']: t for t in tasks}
        down = {blamed['id']}
        grew = True
        while grew:
            grew = False
            for t in tasks:
                if t['id'] not in down and any(d in down for d in t['deps']):
                    down.add(t['id'])
                    grew = True
        order = [t for t in tasks if t['id'] in down]
        rename = {t['key']: f'{t["key"].split("@")[0]}@{n}' for t in order}
        fresh = []
        for t in order:
            retries = dict(t['spec'].get('retries') or {})
            if t['id'] == blamed['id']:
                retries[kind] = int(retries.get(kind, 0)) + 1
            subject = t['spec'].get('subject') or t['subject']
            fresh.append({'key': rename[t['key']], 'subject': f'{subject} ({"targeted retry" if kind == "gate" else "made again"} {n})',
                          'spec': json.dumps({**t['spec'], 'key': rename[t['key']], 'subject': subject, 'args': rekey(t['spec'].get('args', {}), rename),
                                              'supersedes': t['id'], 'generation': n, 'retries': retries}),
                          'deps': [rename[by_id[d]['key']] if d in down else d for d in t['deps']],
                          'effect': t.get('effect') or 'idempotent', 'maxAttempts': t.get('maxAttempts') or 3})
        self.kernel.command({'op': 'task.create', 'by': self.actor, 'workflow': self.workflow, 'tasks': fresh})
        for t in order:
            if t['status'] not in ('DONE', 'FAILED', 'CANCELLED'):
                self.kernel.command({'op': 'task.cancel', 'by': self.actor, 'task': t['id'], 'reason': f'superseded by generation {n} ({kind})'})
        return n, [f['key'] for f in fresh]

    # ---- what an agent with no memory of the conversation reads ---------------------------------------------------------
    def state_of(self, tasks, cp, runner):
        if tasks and all(t['status'] == 'DONE' for t in tasks):
            return 'DONE'
        if runner:
            return 'RUNNING'
        if cp.get('closed_as') and cp.get('state') in ('FAILED', 'CANCELLED'):
            return cp['state']
        if any(t['status'] == 'FAILED' for t in tasks):
            return 'FAILED'
        if tasks and all(t['status'] in ENDED for t in tasks):
            return 'CANCELLED'
        if cp.get('state') in ('INTERRUPTED', 'BLOCKED'):
            return cp['state']
        return 'RECOVERABLE'

    def describe(self):
        """Goal, state, progress, the last step whose files stand, what is next: from the ledger and the checkpoint,
        nothing from a conversation."""
        cp = self.checkpoint()
        tasks = self.tasks()
        runner = self.runner()
        state = self.state_of(tasks, cp, runner)
        problems = self.problems(tasks)
        standing = []
        for at, t in enumerate(tasks):
            if t['status'] == 'DONE' and t['key'] not in problems:
                r = self.result_of(t) or {}
                standing.append((r.get('ended') or '', t, r, at))
        last = max(standing, key=lambda s: (s[0], s[3]), default=None)       # two steps ended in one second: the later in the plan
        by = lambda *wanted: [t['key'] for t in tasks if t['status'] in wanted]
        action = {'DONE': 'nothing: every step is done' + ('' if not problems else '; but some of its files are gone or changed (problems)'),
                  'RUNNING': f'{runner} is running it; wait, or stop it with: mission.py cancel {self.workflow}',
                  'FAILED': 'it ended; a new run is needed once the cause is dealt with',
                  'CANCELLED': 'it ended; a new run is needed to do it after all',
                  'INTERRUPTED': f'continue it when the interruption is over: mission.py resume {self.workflow}',
                  'BLOCKED': f'continue it when the asset is free: mission.py resume {self.workflow}',
                  'RECOVERABLE': f'no process is running it; continue with: mission.py resume {self.workflow}'}[state]
        return {'schema': STATUS_SCHEMA, 'workflow': self.workflow, 'title': cp.get('title'), 'goal': cp.get('goal'), 'state': state,
                'why': cp.get('why') if state == cp.get('state') else None, 'closed_as': cp.get('closed_as'), 'running': runner,
                'progress': {'done': sum(t['status'] == 'DONE' for t in tasks), 'total': len(tasks)},
                'last_valid': None if not last else {'key': last[1]['key'], 'subject': last[1].get('subject'), 'ended': last[0],
                                                     'outputs': [{k: o.get(k) for k in ('role', 'path', 'sha256')} for o in (last[2].get('outputs') or [])[:8]]},
                'next': {'action': action, 'ready': by('READY'), 'running': by('RUNNING'), 'waiting': by('PENDING', 'BLOCKED'), 'lost': by('ORPHANED'),
                         'failed': by('FAILED')},
                'problems': problems,
                'tasks': [{**{k: t.get(k) for k in ('id', 'key', 'status', 'attempts', 'owner', 'subject')}, 'worker': t['spec'].get('worker'),
                           **({'status_from': t['status_from']} if t.get('status_from') else {}),
                           **({'error': self.error_of(t)} if t['status'] == 'FAILED' else {})} for t in tasks],
                'history': (cp.get('log') or [])[-20:],
                'sources': {'ledger': 'cwk task events and live status', 'checkpoint': str(self.dir / 'checkpoint.json') if cp else None,
                            'checkpoint_updated': cp.get('updated')}}

    def cancel(self, reason):
        """Stop the mission as the user: every step not ended is cancelled (the kernel interrupts the one running, and
        the process running it ends the mission); with no process running, the workflow is closed here."""
        cancelled = []
        for t in self.tasks():
            if t['status'] not in ENDED and t['status'] != 'FAILED':
                try:
                    self.kernel.command({'op': 'task.cancel', 'by': 'user', 'task': t['id'], 'reason': reason})
                    cancelled.append(t['key'])
                except KernelError:
                    pass
        deadline = time.time() + 30
        while self.runner() and time.time() < deadline:
            time.sleep(0.5)                              # the running process sees its step cancelled and ends the mission
        cp = self.checkpoint()
        if not self.runner() and not cp.get('closed_as'):
            try:
                self.kernel.command({'op': 'workflow.close', 'by': 'user', 'workflow': self.workflow, 'status': 'CANCELLED'})
            except KernelError:
                pass
            self.history = list(cp.get('log') or []) + [{'at': now(), 'cancelled_by': 'user', 'reason': reason, 'steps': cancelled}]
            self.save_checkpoint(state='CANCELLED', why=reason, closed_as='CANCELLED', ended=now())
        return {'workflow': self.workflow, 'cancelled': cancelled, **{k: v for k, v in self.describe().items() if k in ('state', 'why', 'running', 'progress')}}


# ---- the command -----------------------------------------------------------------------------------------------------------
def connect(args, cfg, workflow=None):
    driver = f'mm-{socket.gethostname()}-{os.getpid()}'
    holder = {}
    kernel = Kernel(args.socket, driver, on_interrupt=lambda item: holder['m'].interrupt(item))
    actor = args.actor
    kernel.command({'op': 'actor.register', 'driver': driver, 'actor': actor, 'runtime': 'sim', 'role': 'multimodal-worker', 'parent': None, 'observed': 'idle'})
    mission = holder['m'] = Mission(kernel, actor, cfg, workflow)
    return kernel, mission


def default_config():
    """The configuration when --config is not given: the one beside this file (a source checkout), else the site's own.
    An installed release is read-only and holds no configuration, so without this a mission started from one had no
    workers and would have kept its state inside the release."""
    beside = HERE / 'mission-config.json'
    site = Path(os.environ.get('OPENCODE_MISSION_CONFIG') or Path.home() / '.config/opencode/mission.json')
    return str(beside if beside.exists() or not site.is_file() else site)


def load_config(path):
    cfg = json.loads(Path(path).read_text()) if Path(path).exists() else {}
    if cfg.get('workers'):
        # the worker registry's config, beside this one unless it says where
        cfg['workers'] = str((Path(path).resolve().parent / os.path.expanduser(cfg['workers'])).resolve())
    if cfg.get('workers_module'):
        # more workers (tests, a site's own steps): a module with WORKERS = {name: function(step, cfg)}
        import importlib.util
        spec = importlib.util.spec_from_file_location('mission_workers', cfg['workers_module'])
        extra = importlib.util.module_from_spec(spec)
        sys.modules['mission'] = sys.modules[__name__]
        spec.loader.exec_module(extra)
        WORKERS.update(extra.WORKERS)
    return cfg


def known_run(cfg, key, spec_sha):
    """A run named by a key happens once: (the workflow an earlier `run` with this key made, None), or (None, the key's
    record to fill in). The record is created exclusively before the workflow is, so two runs at once cannot both make one."""
    record = Path(cfg.get('state_root') or (HERE / 'state')) / 'keys' / f'{hashlib.sha256(key.encode()).hexdigest()}.json'
    record.parent.mkdir(parents=True, exist_ok=True)
    mine = json.dumps({'key': key, 'spec_sha256': spec_sha, 'pid': os.getpid(), 'created': now()})
    for _ in range(2):
        try:
            with open(record, 'x') as f:
                f.write(mine)
            return None, record
        except FileExistsError:
            try:
                held = json.loads(record.read_text())
            except (OSError, ValueError):
                held = {}
            if held.get('spec_sha256') not in (None, spec_sha):
                raise StepError('IDEMPOTENCY_CONFLICT', f'the key {key!r} already names a mission made from another spec ({held.get("workflow") or "being created"})')
            if held.get('workflow'):
                return held['workflow'], record
            if held.get('pid') and os.path.exists(f'/proc/{held["pid"]}'):
                raise StepError('MISSION_BUSY', f'pid {held["pid"]} is creating the mission of key {key!r} right now')
            os.unlink(record)                        # its creator died before the workflow existed: nothing was made
    raise StepError('MISSION_BUSY', f'the record of key {key!r} keeps changing')


def refuse(code, message, status=2):
    print(json.dumps({'error': {'code': code, 'message': message}}), flush=True)
    sys.exit(status)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('op', choices=['run', 'resume', 'status', 'cancel'])
    parser.add_argument('target')
    parser.add_argument('--socket', default=str(Path.home() / '.local/state/cwk/protected/kernel.sock'))
    parser.add_argument('--config', default=default_config())
    parser.add_argument('--actor', default=f'mm:{socket.gethostname()}')
    parser.add_argument('--key', help='run: a name for this run; a second run with the same key continues or reports the first instead of making another')
    parser.add_argument('--reason', default='cancelled by the user', help='cancel: why')
    parser.add_argument('--keep-actor', action='store_true', help='Leave the actor registered when done (tests of a crash).')
    args = parser.parse_args()
    cfg = load_config(args.config)

    if args.op in ('status', 'cancel'):
        # as an operator: reading or stopping a mission must not touch the actor that may be running it
        kernel = Kernel(args.socket, f'mission-op-{os.getpid()}', role='operator')
        mission = Mission(kernel, 'user', cfg, args.target)
        try:
            print(json.dumps(mission.describe() if args.op == 'status' else mission.cancel(args.reason)), flush=True)
        except KernelError as error:
            refuse(error.code, str(error), 1)
        finally:
            kernel.close()
        sys.exit(0)

    workflow, spec, record, replayed = args.target, None, None, False
    if args.op == 'run':
        text = Path(args.target).read_text()
        spec = json.loads(text)
        workflow = None
        key = args.key or spec.get('key')
        if key:
            try:
                workflow, record = known_run(cfg, key, hashlib.sha256(text.encode()).hexdigest())
            except StepError as error:
                refuse(error.code, str(error))
            replayed = bool(workflow)
    lock_holder = None
    if workflow:
        lock_holder = Mission(None, args.actor, cfg, workflow)
        lock_holder.attach(make=True)
        busy = lock_holder.take_lock()
        if busy:
            refuse('MISSION_BUSY', f'{busy} is running {workflow}; a mission is run by one process at a time')
    try:
        kernel, mission = connect(args, cfg, workflow)
    except KernelError as error:
        if record and not workflow:
            record.unlink(missing_ok=True)
        refuse(error.code, str(error), 1)
    if lock_holder:
        mission.lock = lock_holder.lock
    try:
        if not workflow:
            mission.workflow = kernel.command({'op': 'workflow.create', 'by': mission.actor, 'title': spec['title']})['workflow']
            mission.attach(make=True)
            mission.take_lock()
            if record:
                write_durable(record, json.dumps({**json.loads(record.read_text()), 'workflow': mission.workflow}))
            tasks = [{'key': t['key'], 'subject': t['subject'],
                      'spec': json.dumps({'key': t['key'], 'worker': t['worker'], 'args': t.get('args', {}),
                                          **{k: t[k] for k in ('writes', 'timeout_s') if t.get(k)}}),
                      'deps': t.get('deps', []), 'effect': t.get('effect', 'idempotent'), 'maxAttempts': t.get('maxAttempts', 3)} for t in spec['tasks']]
            kernel.command({'op': 'task.create', 'by': mission.actor, 'workflow': mission.workflow, 'tasks': tasks})
            mission.save_checkpoint(title=spec.get('title'), goal=spec.get('goal') or spec.get('title'), key=args.key or spec.get('key'),
                                    spec_file=str(Path(args.target).resolve()), state='CREATED')
        print(json.dumps({'workflow': mission.workflow, 'actor': mission.actor, **({'replayed': True} if replayed else {})}), flush=True)

        def told_to_stop(signum, frame):
            mission.stop_reason = f'the mission process was told to stop (signal {signum})'
            mission.stopping.set()
            mission.interrupt({'payload': {'reason': mission.stop_reason}})
        signal.signal(signal.SIGTERM, told_to_stop)
        signal.signal(signal.SIGINT, told_to_stop)
        state, why, log = mission.run()
        cp = mission.checkpoint()
        intact = not any(entry.get('outputs_intact') is False for entry in log)
        summary = {'workflow': mission.workflow, 'state': state, 'why': why, 'closed_as': cp.get('closed_as'), 'log': log,
                   **({} if intact else {'outputs_intact': False}),
                   **({'replayed': True} if replayed else {}),
                   'tasks': [{'key': t['key'], 'status': t['status'], 'attempts': t.get('attempts')} for t in mission.tasks()],
                   'checkpoint': str(mission.dir / 'checkpoint.json')}
        write_durable(mission.dir / 'mission.json', json.dumps(summary, indent=1))
        print(json.dumps(summary), flush=True)
    except KernelError as error:
        state, intact = 'ERROR', False
        print(json.dumps({'workflow': mission.workflow, 'state': 'ERROR', 'error': {'code': error.code, 'message': str(error)}}), flush=True)
    if not args.keep_actor:
        try:
            kernel.command({'op': 'actor.terminate', 'by': mission.actor, 'actor': mission.actor, 'reason': f'mission {state.lower()}'})
        except KernelError:
            pass
    kernel.close()
    sys.exit(0 if state == 'DONE' and intact else 1)


if __name__ == '__main__':
    main()
