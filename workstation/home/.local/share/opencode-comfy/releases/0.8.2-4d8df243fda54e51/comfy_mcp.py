#!/usr/bin/env python3
"""ComfyUI as OpenCode tools: discover nodes, build and edit graphs, run them, see the result, go back. Standard-library MCP over stdio.

  comfy_mcp.py --url http://127.0.0.1:18188 --home DIR                 serve MCP
  comfy_mcp.py --url ... --home DIR --call TOOL '{"json": "args"}'     one call, prints the result text
  --model-root DIR                                                     a ComfyUI models folder readable here, to hash model files
  --model-host HOST --model-remote-root DIR                            the models are on HOST: ask it over SSH, in the background
  --device-uuid GPU-… [--device-host HOST]                             the GPU ComfyUI must be on, checked by UUID on its host

The image worker of the multimodal runtime (0.8.2): runs can return as soon as ComfyUI holds them (wait false) and be
cancelled by id; capabilities says what this worker can do and proves which GPU it is on; keyframes makes several
candidates from one prompt and its references; edit_image changes an existing picture (img2img, inpainting under a mask,
references for the look), for the frame renderer's anchors and repairs; a run records the device's memory before, at
its peak and after; paid API nodes are refused; models are unloaded after a failure and when the worker sits idle.

Every graph has numbered revisions and every run a receipt, so each change can answer: why, which node, how, what changed in
the picture, did it pass, and how to get back. Nothing is overwritten: restoring makes a new revision equal to an old one.
ComfyUI runs one job at a time, so concurrent agents queue there.

A run file exists before ComfyUI hears of the job (status submitting), so a death at any later moment leaves a record that the
next start or run_status settles against ComfyUI's /queue and /history. Recovery only ever looks: it never submits.
"""
import argparse, base64, contextlib, copy, datetime, fcntl, hashlib, http.client, io, json, math, mimetypes, os, queue, random, re, shlex, socket, struct, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, uuid, zlib
from pathlib import Path, PurePosixPath

VERSION = '0.8.2'

UNET = 'flux3-image-klein-int8-convrot.safetensors'
TEXT_ENCODER = 'qwen3vl_4b_int8_convrot.safetensors'
VAE = 'flux2-vae.safetensors'
MAX_REFERENCES = 5
MAX_CANDIDATES = 4
MIN_SIDE, MAX_SIDE = 64, 4096
JOB_TIMEOUT = 1700
# A job ComfyUI no longer knows about for this long was lost in a restart.
LOST_AFTER = 20
PREVIEW_SIDE = 2000
REF_HEX = 12
NAME = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

# object_info lists the installed models, which can change while this server runs.
SCHEMA_TTL = 60

a = None
schemas = None
schemas_at = 0
schemas_lock = threading.Lock()
write_lock = threading.Lock()
cancels = {}
cancel_of_thread = threading.local()
PROGRESS_EVERY = 15

# A record in one of these has not reached its real end; it can still be settled against ComfyUI. That includes lost:
# twenty seconds without an answer is as much a dropped tunnel as a restart.
UNFINISHED = ('submitting', 'submitted', 'timeout', 'unknown', 'lost')
HISTORY_SCAN = 512
KEY_WAIT = 10

# Model loaders name a file relative to a ComfyUI model folder. An input not listed is looked for in every folder.
MODEL_FOLDERS = {'unet_name': ('diffusion_models', 'unet'), 'clip_name': ('text_encoders', 'clip'), 'vae_name': ('vae',), 'ckpt_name': ('checkpoints',), 'lora_name': ('loras',),
                 'control_net_name': ('controlnet',), 'style_model_name': ('style_models',)}
MODEL_SUFFIXES = ('.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.bin', '.gguf')
MODEL_INPUT = re.compile(r'(^|_)name\d*$')
hash_jobs = queue.Queue()
hash_worker_started = False
hash_worker_lock = threading.Lock()
hash_queued = set()
inspecting = set()
retry_timers = set()

# Models on another host. Each word of a command is quoted on its own, because ssh joins them and a shell over there reads the result.
SSH = ('ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8')
# The worker's GPU by UUID (2026-11-09, the user: bind the V100 by UUID, never assume cuda:0; the 5070 Ti are the LLM's).
GPU_QUERY = ('nvidia-smi', '--query-gpu=uuid,name,compute_cap,memory.used,memory.total,utilization.gpu', '--format=csv,noheader,nounits')
GPU_APPS = ('nvidia-smi', '--query-compute-apps=gpu_uuid,pid,used_memory', '--format=csv,noheader,nounits')
GPU_UUID = re.compile(r'^GPU-[0-9a-fA-F-]{36}$')
DEVICE_CHECK_TTL = 60
device_checked = {}
async_runs = {}
idle_timer = None
idle_lock = threading.Lock()
last_release = {}
REMOTE_HASH = ('nice', '-n', '19', 'ionice', '-c3', 'sha256sum', '--')
REMOTE_RESOLVE = ('readlink', '-e', '-z', '--')
# %f, not %F: %F comes back in the far side's language.
REMOTE_STAT = ('stat', '-c', '%f %s %.9Y', '--')
REMOTE_HOST = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,253}$')
REMOTE_ASK_TIMEOUT = 30
REMOTE_HASH_TIMEOUT = 4 * 3600
remote_ask_lock = threading.Lock()
# An input not listed in MODEL_FOLDERS is looked for in these. A local root can be listed; a remote one is only asked about named paths.
REMOTE_FOLDERS = ('audio_encoders', 'checkpoints', 'clip', 'clip_vision', 'controlnet', 'diffusers', 'diffusion_models', 'embeddings', 'frame_interpolation', 'gligen', 'hypernetworks', 'latent_upscale_models',
                  'loras', 'model_patches', 'optical_flow', 'photomaker', 'style_models', 'text_encoders', 'unet', 'upscale_models', 'vae', 'vae_approx')
# After a failure that time could mend, try again this much later, doubling.
MODEL_RETRY_AFTER = 300
MODEL_RETRY_MOST = 6 * 3600

VERIFY_FIELDS = ('seed', 'noise_seed', 'sampler_name', 'scheduler', 'steps', 'cfg')
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
PNG_TEXT_LIMIT = 64 * 1024 * 1024

# Core reads `run` and `verification` only from the top of a whole JSON text of at most 64 KiB (execution/journal.ts, answerOf). It
# counts UTF-16 units, and a text's UTF-8 bytes are never fewer. Under this an answer goes out as it is.
ANSWER_LIMIT = 60 * 1024
# Each round keeps this many items of a list or node map and this many characters of a text. The last always fits.
ANSWER_TRIMS = ((64, 4000), (32, 1000), (16, 400), (8, 200), (4, 120), (2, 80), (1, 60), (0, 40))
ANSWER_NODE_MAPS = ('seeds', 'checked', 'nodes')
ANSWER_NEWEST_LAST = ('verifications', 'verdicts')
ANSWER_WHOLE_TEXT = ('run', 'graph', 'state', 'kind', 'status', 'ref', 'path', 'at')

# What a defect review searches for. Presence checks alone passed a plate of eggs with no cut face: the same models, asked to
# list what is wrong, found it (evidence/vision-probe-*.json).
DEFECT_CATEGORIES = ('anatomy_hands', 'object_form', 'text_logos', 'food_materials', 'perspective', 'duplicated_merged')
# A checked area counts as searched when review regions cover this much of it.
REVIEW_COVERS = 0.9
CROP_SCALES = (1, 4)
CROP_FORMATS = {'png': ('PNG', 'image/png', 'png'), 'jpeg': ('JPEG', 'image/jpeg', 'jpg')}
# The longest side of one crop, as Core's read gives a view by default.
CROP_SIDE = 2000
# A region whose longer side has fewer source pixels than this holds little detail, whatever it is enlarged to.
SMALL_SOURCE = 512


class ToolError(Exception):
    """A refusal. The client reads "<CODE>: <message> <retry>": a stable upper-case code first (a message that starts
    with one keeps it), then whether calling again can help."""

    def __init__(self, message, code=None, retry=None):
        super().__init__(message)
        self.code, self.retry = code, retry


LEADING_CODE = re.compile(r'^[A-Z][A-Z0-9_]{2,}:')


def error_text(error):
    """What the model reads for a failed call."""
    if isinstance(error, ToolError):
        text = str(error)
        if not LEADING_CODE.match(text):
            text = f'{error.code or "TOOL_REFUSED"}: {text}'
        return f'{text} {error.retry}' if error.retry else text
    return f'INTERNAL_ERROR: {type(error).__name__}: {error}. A fault in this tool, not in the call; calling again only helps if it was passing.'


class Problems:
    """Every violation of one call, collected so the caller gets them all at once with the fix for each."""

    def __init__(self):
        self.items = []

    def add(self, where, problem, fix):
        self.items.append((where, problem, fix))

    def raise_if_any(self, code, required=(), example=None):
        if not self.items:
            return
        lines = [f'{len(self.items)} problem{"s" if len(self.items) > 1 else ""}, all listed. Nothing was recorded.']
        lines += [f'{index}. {where}: {problem} Fix: {fix}' for index, (where, problem, fix) in enumerate(self.items, 1)]
        lines += [f'Required: {line}' for line in required]
        if example is not None:
            lines.append('A call that passes these rules: ' + json.dumps(example, ensure_ascii=False, separators=(',', ':')))
        raise ToolError('\n'.join(lines), code=code, retry='Retrying helps once every listed problem is fixed; the same call again does not.')


def call(path, body=None, timeout=30, headers=None):
    data = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(a.url + path, data=data, headers=headers or {'content-type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def object_info():
    global schemas, schemas_at
    with schemas_lock:
        if schemas is None or time.time() - schemas_at > SCHEMA_TTL:
            schemas = json.loads(call('/object_info', timeout=120))
            schemas_at = time.time()
        return schemas


def cancelled():
    event = getattr(cancel_of_thread, 'event', None)
    return event is not None and event.is_set()


def report(message):
    """An MCP progress notification, when the caller asked for them: this tool owns the wait, so it says how it stands."""
    token = getattr(cancel_of_thread, 'progress_token', None)
    if token is None or a.call:
        return
    cancel_of_thread.progress_count = getattr(cancel_of_thread, 'progress_count', 0) + 1
    with write_lock:
        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': cancel_of_thread.progress_count, 'message': message}}) + '\n')
        sys.stdout.flush()


def cancel_job(prompt_id, settle_s=15):
    """Take a job off the queue, or stop it if it is the one on the GPU, and wait (bounded) until ComfyUI no longer has
    it: an interrupt lands between sampling steps, so "cancelled" is said only once it was seen (2026-11-09, V100: the
    queue still showed the job right after /interrupt; its history then said execution_interrupted)."""
    seen = {'asked': now(), 'interrupted': False}
    try:
        call('/queue', {'delete': [prompt_id]})
        deadline = time.time() + settle_s
        while True:
            known, running = known_to_comfy(prompt_id)
            if running and not seen['interrupted']:
                call('/interrupt', {'prompt_id': prompt_id})
                seen['interrupted'] = True
            if not known:
                seen['settled'] = 'ComfyUI no longer has it'
                break
            if time.time() > deadline:
                seen['settled'] = f'still {"running" if running else "queued"} after {settle_s}s'
                break
            time.sleep(0.5)
    except (urllib.error.URLError, OSError) as error:
        seen['settled'] = f'ComfyUI did not answer: {error}'[:200]
    return seen


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def resolve_file(value):
    """A path, or a media:<hash> handle for a file this tool made or OpenCode archived."""
    if value.startswith('media:'):
        prefix = value[6:]
        roots = [Path(a.home) / 'images', Path(a.archive)]
        matches = [p for root in roots for p in root.glob(prefix + '*') if p.is_file() and not p.name.endswith('.partial')] if len(prefix) >= 12 else []
        # The same bytes can sit in both places; they are one file.
        if len({sha256(p.read_bytes()) for p in matches}) != 1:
            raise ToolError(f'{value}: {len(matches)} files match. Use a ref exactly as a receipt or media list gives it.')
        return matches[0]
    path = Path(value).expanduser()
    if not path.is_file():
        raise ToolError(f'{value}: no such file')
    return path


def upload_file(value):
    path = resolve_file(value)
    raw = path.read_bytes()
    digest = sha256(raw)
    name = f'{digest[:24]}{path.suffix.lower() or ".png"}'
    boundary = uuid.uuid4().hex
    kind = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\nContent-Type: {kind}\r\n\r\n'.encode() + raw +
            f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--{boundary}--\r\n'.encode())
    call('/upload/image', body, timeout=300, headers={'content-type': f'multipart/form-data; boundary={boundary}'})
    return {'input_name': name, 'source': str(path), 'sha256': digest}


# Durable records -----------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def store_lock():
    """One writer at a time over the run records and keys. Every OpenCode client runs its own copy of this server on the
    same home, and flock on a fresh open excludes threads of one process as well. Not reentrant; keep it short."""
    with (Path(a.home) / '.store.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def fsync_dir(path):
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_durable(path, text):
    """On disk, whole, or not at all. The temporary name does not match the *.json that readers list."""
    scratch = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    with scratch.open('w') as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    os.replace(scratch, path)
    fsync_dir(path.parent)


def save_record(path, record):
    write_durable(path, json.dumps(record, ensure_ascii=False, indent=1))


def update_record(path, change):
    with store_lock():
        record = json.loads(path.read_text())
        change(record)
        save_record(path, record)
    return record


def process_start(pid):
    """The kernel's start time of a live process, so a reused pid is not taken for the one that wrote a record."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if fields[0] in 'ZX' else fields[19]


def owner_here():
    return {'pid': os.getpid(), 'start': process_start(os.getpid()), 'host': socket.gethostname()}


def owner_alive(owner):
    return bool(owner) and owner.get('host') == socket.gethostname() and process_start(owner.get('pid')) == owner.get('start')


# Graph store ---------------------------------------------------------------------------------------------------------

def graph_dir(graph):
    if not NAME.match(str(graph)):
        raise ToolError(f'bad graph id: {graph}')
    path = Path(a.home) / 'graphs' / str(graph)
    if not path.is_dir():
        known = sorted(p.name for p in (Path(a.home) / 'graphs').glob('*'))[-20:]
        raise ToolError(f'no graph {graph}. Known: {known}')
    return path


def revision_path(graph, revision):
    return graph_dir(graph) / 'revisions' / f'{int(revision):06d}.json'


def head_of(graph):
    revisions = sorted((graph_dir(graph) / 'revisions').glob('*.json'))
    if not revisions:
        raise ToolError(f'graph {graph} has no revisions')
    return int(revisions[-1].stem)


def load_revision(graph, revision=None):
    revision = head_of(graph) if revision is None else int(revision)
    path = revision_path(graph, revision)
    if not path.exists():
        raise ToolError(f'graph {graph} has no revision {revision}; head is {head_of(graph)}.', code='REVISION_NOT_FOUND',
                        retry='Calling again will not help: use a revision from graph_history.')
    return json.loads(path.read_text())


def save_revision(graph, nodes, intent, ops, diff, session, parent):
    revision = parent + 1
    record = {'graph': graph, 'revision': revision, 'parent': parent or None, 'intent': intent, 'ops': ops, 'diff': diff, 'session': session, 'created': now(), 'nodes': nodes}
    # Exclusive create: two agents racing on one graph cannot silently overwrite each other.
    with revision_path(graph, revision).open('x') as out:
        json.dump(record, out, ensure_ascii=False, indent=1)
    return record


def is_link(value):
    return isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], int)


def describe(value):
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 200 else text[:197] + '...'


def diff_nodes(old, new):
    lines = []
    for node in sorted(set(old) | set(new)):
        if node not in old:
            lines.append(f'+ node {node} {new[node]["class_type"]}')
        elif node not in new:
            lines.append(f'- node {node} {old[node]["class_type"]}')
        else:
            if old[node]['class_type'] != new[node]['class_type']:
                lines.append(f'~ node {node} class {old[node]["class_type"]} -> {new[node]["class_type"]}')
            before, after = old[node].get('inputs', {}), new[node].get('inputs', {})
            for key in sorted(set(before) | set(after)):
                if before.get(key, '<unset>') != after.get(key, '<unset>'):
                    lines.append(f'~ node {node} {new[node]["class_type"]}.{key}: {describe(before.get(key, "<unset>"))} -> {describe(after.get(key, "<unset>"))}')
    return lines


def input_spec(class_type, name):
    info = object_info().get(class_type)
    if not info:
        return None
    for group in ('required', 'optional'):
        spec = info.get('input', {}).get(group, {}).get(name)
        if spec is not None:
            return spec
    return None


def check_value(class_type, name, value, nodes, problems):
    """What can be known before ComfyUI runs it: the input exists, a link has the right type, a choice is on the list."""
    spec = input_spec(class_type, name)
    if spec is None:
        # Dynamic inputs (images.image0, resolution.megapixels) are not listed one by one.
        if '.' not in name:
            info = object_info().get(class_type, {}).get('input', {})
            names = [*info.get('required', {}), *info.get('optional', {})]
            problems.append(f'{class_type} has no input {name}. It has: {names}')
        return
    kind = spec[0]
    if is_link(value):
        source = nodes.get(value[0])
        if source is None:
            problems.append(f'{class_type}.{name} links to missing node {value[0]}')
            return
        outputs = object_info().get(source['class_type'], {}).get('output', [])
        if value[1] >= len(outputs):
            problems.append(f'{class_type}.{name} links to output {value[1]} of {source["class_type"]}, which has {len(outputs)}')
        elif isinstance(kind, str) and outputs[value[1]] not in (kind, '*') and kind != '*':
            problems.append(f'{class_type}.{name} wants {kind} but {source["class_type"]} output {value[1]} is {outputs[value[1]]}')
    elif isinstance(kind, list) and value not in kind:
        problems.append(f'{class_type}.{name}: {describe(value)} is not one of {kind[:40]}')


def validate(nodes):
    problems, paid = [], []
    for node, body in nodes.items():
        if body.get('class_type') not in object_info():
            problems.append(f'node {node}: unknown class {body.get("class_type")}. Use the nodes tool to search.')
            continue
        if object_info()[body['class_type']].get('api_node'):
            paid.append(f'node {node} {body["class_type"]} is a paid API node: refused. This worker runs local models on its own GPU and never submits a paid job.')
            continue
        for name, value in body.get('inputs', {}).items():
            check_value(body['class_type'], name, value, nodes, problems)
        info = object_info()[body['class_type']].get('input', {}).get('required', {})
        for name, spec in info.items():
            # Hidden and dynamic required inputs have their own spelling; a missing plain one fails only at run time otherwise.
            if name not in body.get('inputs', {}) and not any(key.startswith(name + '.') for key in body.get('inputs', {})) and not str(spec[0]).startswith('COMFY_'):
                problems.append(f'node {node} {body["class_type"]}: required input {name} is not set')
    return paid + problems


OP_SHAPES = ('{"op":"set","node":"4","input":"text","value":"..."}, {"op":"connect","node":"8","input":"positive","from":"30","output":0}, '
             '{"op":"add","node":"31","class_type":"...","inputs":{}}, {"op":"remove","node":"31"}, {"op":"unset","node":"31","input":"x"}, '
             '{"op":"import","from_graph":"id","prefix":"b"}')


def apply_ops(nodes, ops, problems=None):
    """The nodes after ops. With problems, every op is tried and each bad one is recorded there (and skipped) instead
    of stopping at the first."""
    nodes = copy.deepcopy(nodes)
    for index, op in enumerate(ops):
        if problems is None:
            apply_op(nodes, index, op)
            continue
        try:
            apply_op(nodes, index, op)
        except ToolError as error:
            problems.add(f'ops[{index}]', str(error).split(': ', 1)[-1], 'see the op shapes below.')
        except KeyError as error:
            problems.add(f'ops[{index}]', f'missing {error}.', 'see the op shapes below.')
        except (TypeError, ValueError, AttributeError) as error:
            problems.add(f'ops[{index}]', f'not an op of the right shape ({error}).', 'see the op shapes below.')
    return nodes


def apply_op(nodes, index, op):
    """One op applied to nodes in place, or a ToolError saying what is wrong with it."""
    if not isinstance(op, dict):
        raise ToolError(f'op {index}: an op is an object')
    kind = op.get('op')
    where = f'op {index} ({kind})'
    if kind == 'add':
        node = str(op.get('node') or next(str(n) for n in range(1, 100000) if str(n) not in nodes))
        if node in nodes:
            raise ToolError(f'{where}: node {node} already exists')
        nodes[node] = {'class_type': op['class_type'], 'inputs': copy.deepcopy(op.get('inputs') or {})}
    elif kind == 'remove':
        node = str(op['node'])
        if node not in nodes:
            raise ToolError(f'{where}: no node {node}')
        users = [f'{other}.{name}' for other, body in nodes.items() for name, value in body.get('inputs', {}).items() if is_link(value) and value[0] == node and other != node]
        if users:
            raise ToolError(f'{where}: node {node} still feeds {users}. Reconnect or remove those first.')
        del nodes[node]
    elif kind == 'set':
        node = str(op['node'])
        if node not in nodes:
            raise ToolError(f'{where}: no node {node}')
        value = upload_file(op['file'])['input_name'] if 'file' in op else op['value']
        nodes[node].setdefault('inputs', {})[op['input']] = value
    elif kind == 'connect':
        node, source = str(op['node']), str(op['from'])
        if node not in nodes or source not in nodes:
            raise ToolError(f'{where}: node {node if node not in nodes else source} does not exist')
        nodes[node].setdefault('inputs', {})[op['input']] = [source, int(op.get('output', 0))]
    elif kind == 'unset':
        node = str(op['node'])
        if node not in nodes or op['input'] not in nodes[node].get('inputs', {}):
            raise ToolError(f'{where}: node {node} has no input {op["input"]} set')
        del nodes[node]['inputs'][op['input']]
    elif kind == 'import':
        other = load_revision(op['from_graph'], op.get('revision'))['nodes']
        prefix = str(op['prefix'])
        for node, body in other.items():
            body = copy.deepcopy(body)
            for name, value in body.get('inputs', {}).items():
                if is_link(value):
                    body['inputs'][name] = [prefix + value[0], value[1]]
            if prefix + node in nodes:
                raise ToolError(f'{where}: node {prefix + node} already exists; pick another prefix')
            nodes[prefix + node] = body
    else:
        raise ToolError(f'{where}: unknown op. Use add, remove, set, connect, unset or import.')


def klein_graph(prompt, width, height, steps, alpha, seed, references, megapixels=1.0):
    shift = math.log(alpha)
    nodes = {
        '1': {'class_type': 'UNETLoader', 'inputs': {'unet_name': UNET, 'weight_dtype': 'default'}},
        '2': {'class_type': 'CLIPLoader', 'inputs': {'clip_name': TEXT_ENCODER, 'type': 'flux3', 'device': 'default'}},
        '3': {'class_type': 'VAELoader', 'inputs': {'vae_name': VAE}},
        '4': {'class_type': 'CLIPTextEncode', 'inputs': {'clip': ['2', 0], 'text': prompt}},
        '5': {'class_type': 'CLIPTextEncode', 'inputs': {'clip': ['2', 0], 'text': ''}},
        '6': {'class_type': 'EmptyFlux2LatentImage', 'inputs': {'width': width, 'height': height, 'batch_size': 1}},
        '7': {'class_type': 'ModelSamplingFlux', 'inputs': {'model': ['1', 0], 'max_shift': shift, 'base_shift': shift, 'width': 1024, 'height': 1024}},
        '8': {'class_type': 'KSampler', 'inputs': {'model': ['7', 0], 'positive': ['4', 0], 'negative': ['5', 0], 'latent_image': ['6', 0], 'seed': seed,
                                                   'steps': steps, 'cfg': 1.0, 'sampler_name': 'euler', 'scheduler': 'simple', 'denoise': 1.0}},
        '9': {'class_type': 'VAEDecode', 'inputs': {'samples': ['8', 0], 'vae': ['3', 0]}},
        '10': {'class_type': 'SaveImage', 'inputs': {'images': ['9', 0], 'filename_prefix': 'opencode/klein'}},
    }
    if max(width, height) > 1536:
        # The whole VAE decode of a big latent is what runs out of memory first; tiles give the same picture for less.
        nodes['9'] = {'class_type': 'VAEDecodeTiled', 'inputs': {'samples': ['8', 0], 'vae': ['3', 0], 'tile_size': 1024, 'overlap': 128, 'temporal_size': 64, 'temporal_overlap': 8}}
    if references:
        reference = {'positive': ['4', 0], 'negative': ['5', 0], 'vae': ['3', 0], 'resolution': 'resize', 'resolution.megapixels': megapixels}
        for index, name in enumerate(references):
            nodes[f'2{index}'] = {'class_type': 'LoadImage', 'inputs': {'image': name}}
            reference[f'images.image{index}'] = [f'2{index}', 0]
        nodes['30'] = {'class_type': 'ReferenceMultiLatent', 'inputs': reference}
        nodes['8']['inputs']['positive'] = ['30', 0]
        nodes['8']['inputs']['negative'] = ['30', 1]
    return nodes


def edit_graph(prompt, image, width, height, steps, alpha, seed, denoise, mask=None, references=(), megapixels=1.0):
    """Klein on an existing picture: encoded by the model's VAE and re-noised by `denoise` (img2img); with a mask, only
    where the mask is white is the latent re-noised (a latent noise mask: elsewhere it is kept); references guide the
    look as in generate. Nothing here conditions on depth or normals: geometry reaches the model only through the
    picture itself."""
    nodes = klein_graph(prompt, width, height, steps, alpha, seed, references, megapixels)
    del nodes['6']
    nodes['40'] = {'class_type': 'LoadImage', 'inputs': {'image': image}}
    nodes['41'] = {'class_type': 'VAEEncode', 'inputs': {'pixels': ['40', 0], 'vae': ['3', 0]}}
    latent = ['41', 0]
    if mask:
        nodes['42'] = {'class_type': 'LoadImageMask', 'inputs': {'image': mask, 'channel': 'red'}}
        nodes['43'] = {'class_type': 'SetLatentNoiseMask', 'inputs': {'samples': ['41', 0], 'mask': ['42', 0]}}
        latent = ['43', 0]
    nodes['8']['inputs'].update(latent_image=latent, denoise=denoise)
    nodes['10']['inputs']['filename_prefix'] = 'opencode/edit'
    return nodes


# Running -------------------------------------------------------------------------------------------------------------

def known_to_comfy(prompt_id):
    queue = json.loads(call('/queue'))
    running = [item[1] for item in queue.get('queue_running', [])]
    pending = [item[1] for item in queue.get('queue_pending', [])]
    return prompt_id in running or prompt_id in pending, prompt_id in running


def probe(path):
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height', '-of', 'json', str(path)], capture_output=True, text=True, timeout=60).stdout
        stream = json.loads(out)['streams'][0]
        return stream['width'], stream['height']
    except (ValueError, KeyError, IndexError, OSError, subprocess.SubprocessError):
        return None, None


def compare(old, new):
    """How much the picture changed against the same output of the previous run."""
    try:
        run = subprocess.run(['ffmpeg', '-hide_banner', '-nostats', '-i', str(old), '-i', str(new), '-lavfi', '[0:v]scale=1024:1024:flags=bicubic[a];[1:v]scale=1024:1024:flags=bicubic[b];[a][b]ssim',
                              '-f', 'null', '-'], capture_output=True, text=True, timeout=120)
        match = re.search(r'All:([0-9.]+)', run.stderr)
        return {'against': f'media:{Path(old).stem[:REF_HEX]}', 'ssim': float(match.group(1))} if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def preview(path):
    """A view small enough to hand to a model; the file at `path` stays the full original."""
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / 'view.jpg'
        subprocess.run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-i', str(path), '-frames:v', '1', '-vf',
                        f"scale='min({PREVIEW_SIDE},iw)':'min({PREVIEW_SIDE},ih)':force_original_aspect_ratio=decrease", '-q:v', '2', str(target)], check=True, timeout=120)
        return target.read_bytes()


def collect_outputs(graph, run_id, history):
    outputs = []
    store = Path(a.home) / 'images'
    store.mkdir(parents=True, exist_ok=True)
    earlier = previous_outputs(graph, run_id)
    for node, produced in history.get('outputs', {}).items():
        for key, files in produced.items():
            if not isinstance(files, list):
                continue
            for item in files:
                if not (isinstance(item, dict) and 'filename' in item) or item.get('type') not in ('output', 'temp'):
                    continue
                raw = call('/view?' + urllib.parse.urlencode({k: item.get(k, '') for k in ('filename', 'subfolder', 'type')}), timeout=300)
                digest = sha256(raw)
                path = store / f'{digest[:REF_HEX]}{Path(item["filename"]).suffix or ".png"}'
                if not path.exists():
                    # A death in the middle must not leave a short file that later passes for this hash.
                    partial = path.with_name(f'{path.name}.{uuid.uuid4().hex[:6]}.partial')
                    partial.write_bytes(raw)
                    os.replace(partial, path)
                width, height = probe(path)
                entry = {'node': node, 'kind': key, 'ref': f'media:{digest[:REF_HEX]}', 'path': str(path), 'sha256': digest, 'bytes': len(raw), 'width': width, 'height': height}
                if node in earlier and earlier[node] != str(path) and Path(earlier[node]).exists():
                    entry['change_since_previous_run'] = compare(earlier[node], path)
                elif node in earlier and earlier[node] == str(path):
                    entry['change_since_previous_run'] = {'identical': True}
                outputs.append(entry)
    return outputs


def seeds_of(nodes):
    """The seed each node really used. A linked seed is followed to the literal behind it; one that cannot be followed says so."""
    def literal(value, depth=0):
        if is_link(value) and depth < 16:
            source = nodes.get(value[0], {}).get('inputs', {})
            for name in ('value', 'seed', 'noise_seed', 'int', 'number'):
                if name in source:
                    return literal(source[name], depth + 1)
            return None
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    found = {}
    for node in sorted(nodes, key=lambda n: (not str(n).isdigit(), int(n) if str(n).isdigit() else 0, str(n))):
        for name in ('seed', 'noise_seed'):
            value = (nodes[node].get('inputs') or {}).get(name)
            if value is None:
                continue
            real = literal(value)
            found.setdefault(node, {})[name] = {'unresolved_link': value} if real is None else real
    return found


def seed_fields(seeds):
    """Top-level seed: the one the graph used; with several different ones, the first node's, and seed_varies says to read seeds."""
    values = [value for per_node in seeds.values() for value in per_node.values() if isinstance(value, int)]
    fields = {'seed': values[0] if values else None, 'seeds': seeds}
    if len(set(values)) > 1:
        fields['seed_varies'] = True
    return fields


def with_derived_seed(record):
    """Runs from before 0.6.2 hold seed null although the workflow beside it has one. Answered from there; the file is left alone."""
    if record.get('seed') is None and not record.get('seeds') and record.get('workflow'):
        derived = seed_fields(seeds_of(record['workflow']))
        if derived['seed'] is not None:
            return {**record, **derived, 'seed_source': 'derived_from_workflow'}
    return record


# Models --------------------------------------------------------------------------------------------------------------

def models_named(nodes):
    """The model files a graph names, as names only: looking at the disk happens off this path."""
    named = []
    for node, body in nodes.items():
        for name, value in (body.get('inputs') or {}).items():
            if isinstance(value, str) and MODEL_INPUT.search(name) and value.lower().endswith(MODEL_SUFFIXES):
                named.append({'node': node, 'class_type': body.get('class_type'), 'input': name, 'name': value, 'state': 'pending'})
    return named


def folders_of(entry):
    """The model folders this input looks in, or None if it is not known which."""
    key = re.sub(r'\d+$', '', entry['input'])
    return ('clip_vision',) if 'vision' in str(entry.get('class_type')).lower() else MODEL_FOLDERS.get(key)


def locate_model(entry):
    """The one file this name means here, or why that cannot be said. Never a guess between candidates."""
    roots = getattr(a, 'model_root', None) or []
    if not roots:
        return None, 'no --model-root: ComfyUI is reached by URL and its model files are not readable from this process'
    relative = PurePosixPath(entry['name'])
    if relative.is_absolute() or '..' in relative.parts:
        return None, 'the name points outside the model folders'
    folders = folders_of(entry)
    found = set()
    for root in roots:
        root = Path(root).expanduser()
        try:
            places = [root / folder for folder in folders] if folders else [place for place in root.iterdir() if place.is_dir()]
        except OSError:
            places = []
        found |= {os.path.realpath(place / relative) for place in places if (place / relative).is_file()}
    if not found:
        return None, 'not found under --model-root'
    if len(found) > 1:
        return None, f'more than one file has this name: {sorted(found)}'
    return found.pop(), None


def model_cache_path(path, size, mtime_ns):
    # A path on another host is not the same file as that path here.
    host = getattr(a, 'model_host', None)
    where = f'{host}:{path}' if host else path
    return Path(a.home) / 'model-hashes' / f'{sha256(f"{where}|{size}|{mtime_ns}".encode())}.json'


def cached_model_hash(path, size, mtime_ns):
    try:
        return json.loads(model_cache_path(path, size, mtime_ns).read_text())['sha256']
    except (OSError, ValueError, KeyError):
        return None


def hash_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        while chunk := source.read(16 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def hash_model(path, size, mtime_ns):
    """(sha256, None), or (None, why). Computed once for a path, size and mtime, across every copy of this server."""
    cache = model_cache_path(path, size, mtime_ns)
    cache.parent.mkdir(exist_ok=True)
    with cache.with_suffix('.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        known = cached_model_hash(path, size, mtime_ns)
        if known:
            return known, None
        try:
            digest = hash_file(path)
            after = os.stat(path)
        except OSError as error:
            return None, f'cannot read: {error}'
        if (after.st_size, after.st_mtime_ns) != (size, mtime_ns):
            return None, 'the file changed after this run named it'
        write_durable(cache, json.dumps({'path': path, 'size': size, 'mtime_ns': mtime_ns, 'sha256': digest, 'at': now()}))
        return digest, None


class RemoteUnanswered(Exception):
    """The host could not be asked or gave no usable answer. Says nothing about the file, so it is worth asking again later."""


def remote_mode():
    return bool(getattr(a, 'model_host', None))


def last_line(raw):
    lines = [line.strip() for line in raw.decode('utf8', 'replace').splitlines() if line.strip()]
    return lines[-1][:300] if lines else 'no message'


def remote_ask(words, timeout=REMOTE_ASK_TIMEOUT, pass_fds=()):
    """One fixed command on the model host. stdin stays away from it: here that is the JSON-RPC stream."""
    try:
        done = subprocess.run([*SSH, a.model_host, *map(shlex.quote, words)], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, pass_fds=pass_fds)
    except subprocess.TimeoutExpired:
        raise RemoteUnanswered(f'ssh {a.model_host}: no answer in {timeout}s')
    except OSError as error:
        raise RemoteUnanswered(f'ssh {a.model_host}: {error}')
    if done.returncode == 255:
        raise RemoteUnanswered(f'ssh {a.model_host}: {last_line(done.stderr)}')
    return done


def under_remote_root(path):
    """Inside a named root by whole path components, with nothing in it that could climb back out."""
    place = PurePosixPath(path)
    if not place.is_absolute() or '..' in place.parts:
        return False
    return any(place != PurePosixPath(root) and place.is_relative_to(root) for root in a.model_remote_root)


def remote_facts(path):
    """(st_mode, size, mtime_ns) of a path on the host. Not followed: a path that became a link since it was resolved is not a regular file."""
    done = remote_ask([*REMOTE_STAT, path])
    if done.returncode != 0:
        raise RemoteUnanswered(f'stat on {a.model_host}: {last_line(done.stderr)}')
    match = re.fullmatch(rb'([0-9a-f]+) (\d+) (\d+)\.(\d{9})\s*', done.stdout)
    if not match:
        raise RemoteUnanswered(f'stat on {a.model_host} gave no facts')
    return int(match[1], 16), int(match[2]), int(match[3]) * 10 ** 9 + int(match[4])


def plain_text(text):
    return not any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in text)


def locate_remote_model(entry):
    """The one file on the host this name means: (path, None). A name is refused before anything is asked. (None, why) never changes with time."""
    name = entry['name']
    relative = PurePosixPath(name)
    if not plain_text(name):
        return None, 'refused: the name has control characters'
    if relative.is_absolute() or '..' in relative.parts:
        return None, 'refused: the name points outside --model-remote-root'
    candidates = [str(PurePosixPath(root) / folder / relative) for root in a.model_remote_root for folder in folders_of(entry) or REMOTE_FOLDERS]
    if not candidates or not all(under_remote_root(place) for place in candidates):
        return None, 'refused: the name points outside --model-remote-root'
    done = remote_ask([*REMOTE_RESOLVE, *candidates])
    # readlink exits 1 when any one of them is missing, and still prints the others.
    found = {part.decode('utf8', 'surrogateescape') for part in done.stdout.split(b'\0') if part}
    if not found:
        raise RemoteUnanswered(f'not found under --model-remote-root on {a.model_host}')
    if len(found) > 1:
        return None, f'more than one file has this name: {sorted(found)}'
    path = found.pop()
    if not plain_text(path):
        return None, 'refused: it resolves to a path with control characters'
    if not under_remote_root(path):
        return None, f'refused: it resolves to {path}, outside --model-remote-root'
    return path, None


def changed_since(record):
    """From when a file's mtime means it is not what this run named, in ns. A retry can come hours after the run."""
    try:
        return int(datetime.datetime.strptime(record.get('started') or '', '%Y-%m-%dT%H:%M:%S%z').timestamp() + 1) * 10 ** 9
    except ValueError:
        return None


def measure_remote(entry, since):
    """What the host says of this model, as fields for its record. Only looks, and never holds up anything but this thread."""
    try:
        with remote_ask_lock:
            path, reason = locate_remote_model(entry)
            if not path:
                return {'state': 'unavailable', 'reason': reason}
            mode, size, mtime_ns = remote_facts(path)
    except RemoteUnanswered as error:
        return {'state': 'unavailable', 'reason': str(error), 'retry': True}
    facts = {'host': a.model_host, 'path': path}
    if mode & 0o170000 != 0o100000:
        return {**facts, 'state': 'unavailable', 'reason': 'not a regular file'}
    if since is not None and mtime_ns > since:
        return {**facts, 'state': 'unavailable', 'reason': 'the file changed after this run named it'}
    return {**facts, 'size': size, 'mtime_ns': mtime_ns}


def hash_remote_model(path, size, mtime_ns):
    """(sha256, None, False), or (None, why, whether later could differ). Across every copy of this server: one remote hash at a time, once
    for a path, size and mtime. ssh inherits the lock, so a server that dies in the middle does not let a second hash start beside the first."""
    cache = model_cache_path(path, size, mtime_ns)
    cache.parent.mkdir(exist_ok=True)
    with (cache.parent / '.remote-hash.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        known = cached_model_hash(path, size, mtime_ns)
        if known:
            return known, None, False
        try:
            if remote_facts(path)[1:] != (size, mtime_ns):
                return None, 'the file changed after this run named it', False
            done = remote_ask([*REMOTE_HASH, path], timeout=REMOTE_HASH_TIMEOUT, pass_fds=(handle.fileno(),))
            if done.returncode != 0:
                raise RemoteUnanswered(f'sha256sum on {a.model_host}: {last_line(done.stderr)}')
            # sha256sum puts a backslash first when it had to escape the name.
            match = re.match(rb'\\?([0-9a-f]{64})  ', done.stdout)
            if not match:
                raise RemoteUnanswered(f'sha256sum on {a.model_host} gave no hash')
            if remote_facts(path)[1:] != (size, mtime_ns):
                return None, 'the file changed after this run named it', False
        except RemoteUnanswered as error:
            return None, str(error), True
        digest = match[1].decode()
        write_durable(cache, json.dumps({'host': a.model_host, 'path': path, 'size': size, 'mtime_ns': mtime_ns, 'sha256': digest, 'at': now()}, ensure_ascii=True))
        return digest, None, False


def model_due(entry):
    """An entry to work on now: not looked at yet, or a failure whose time to try again has come."""
    if entry.get('state') == 'pending':
        return True
    return entry.get('state') == 'unavailable' and isinstance(entry.get('retry_at'), (int, float)) and entry['retry_at'] <= time.time()


def mark_retry(entry):
    entry['attempts'] = entry.get('attempts', 0) + 1
    entry['retry_at'] = round(time.time() + min(MODEL_RETRY_MOST, MODEL_RETRY_AFTER * 2 ** (entry['attempts'] - 1)), 1)


def schedule_model_retry(run_path, record):
    """Without waiting for anyone to ask about this run. A server that stops before then leaves retry_at for the next start to find."""
    times = [entry['retry_at'] for entry in record.get('models') or [] if entry.get('state') == 'unavailable' and isinstance(entry.get('retry_at'), (int, float))]
    if not times:
        return
    with hash_worker_lock:
        if run_path in retry_timers:
            return
        retry_timers.add(run_path)

    def fire():
        with hash_worker_lock:
            retry_timers.discard(run_path)
        start_model_inspection(run_path)
    timer = threading.Timer(max(0, min(times) - time.time()) + 0.05, fire)
    timer.daemon = True
    timer.start()


def hash_worker():
    while True:
        job = hash_jobs.get()
        run_path, path, size, mtime_ns = job
        try:
            digest, reason, retry = hash_remote_model(path, size, mtime_ns) if remote_mode() else (*hash_model(path, size, mtime_ns), False)

            def fill(record):
                for entry in record.get('models') or []:
                    if entry.get('state') == 'pending' and (entry.get('path'), entry.get('size'), entry.get('mtime_ns')) == (path, size, mtime_ns):
                        entry.update({'state': 'hashed', 'sha256': digest} if digest else {'state': 'unavailable', 'reason': reason})
                        if retry:
                            mark_retry(entry)
            schedule_model_retry(run_path, update_record(run_path, fill))
        except Exception as error:
            print(f'comfy: hashing {path}: {error}', file=sys.stderr)
        finally:
            with hash_worker_lock:
                hash_queued.discard(job)


def inspect_models(run_path):
    """Size and mtime now, and whatever the cache knows; the hash itself goes to the one background worker. Nothing waits for this."""
    global hash_worker_started
    try:
        current = json.loads(run_path.read_text())
        pending = [entry for entry in current.get('models') or [] if model_due(entry)]
        since = changed_since(current)
        host = getattr(a, 'model_host', None)
        measured = {}
        for entry in pending:
            label = (entry['node'], entry['input'])
            if 'size' in entry and entry.get('host') != host:
                # The facts are about a file on another machine; a same-named file here is not it.
                measured[label] = {'state': 'unavailable', 'reason': f'measured on {entry.get("host") or "this host"}, and this server hashes on {host or "this host"}', 'retry': True}
                continue
            if 'size' in entry:
                measured[label] = {key: entry[key] for key in ('path', 'size', 'mtime_ns')}
                continue
            if host:
                measured[label] = measure_remote(entry, since)
                continue
            path, reason = locate_model(entry)
            try:
                stat = os.stat(path) if path else None
            except OSError as error:
                path, reason = None, f'cannot read: {error}'
            if not path:
                measured[label] = {'state': 'unavailable', 'reason': reason}
                continue
            if not os.access(path, os.R_OK):
                measured[label] = {'state': 'unavailable', 'reason': 'cannot read: permission denied', 'path': path}
                continue
            measured[label] = {'path': path, 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
        for facts in measured.values():
            if 'state' not in facts:
                known = cached_model_hash(facts['path'], facts['size'], facts['mtime_ns'])
                if known:
                    facts.update(state='hashed', sha256=known)

        def fill(record):
            for entry in record.get('models') or []:
                facts = measured.get((entry['node'], entry['input']))
                if facts is None or not model_due(entry):
                    continue
                for stale in ('reason', 'retry_at'):
                    entry.pop(stale, None)
                entry.update({'state': 'pending', **{key: value for key, value in facts.items() if key != 'retry'}})
                if facts.get('retry'):
                    mark_retry(entry)
        schedule_model_retry(run_path, update_record(run_path, fill))
        # One-shot --call would exit in the middle of a many-GB hash and lose it. The entry stays pending for a server to finish.
        jobs = {(run_path, facts['path'], facts['size'], facts['mtime_ns']) for facts in measured.values() if 'state' not in facts and not (host and a.call)}
        if jobs:
            with hash_worker_lock:
                if not hash_worker_started:
                    hash_worker_started = True
                    threading.Thread(target=hash_worker, daemon=True).start()
                jobs -= hash_queued
                hash_queued.update(jobs)
            for job in jobs:
                hash_jobs.put(job)
    except Exception as error:
        print(f'comfy: inspecting models of {run_path}: {error}', file=sys.stderr)


def start_model_inspection(run_path):
    with hash_worker_lock:
        if run_path in inspecting:
            return
        inspecting.add(run_path)

    def inspect():
        try:
            inspect_models(run_path)
        finally:
            with hash_worker_lock:
                inspecting.discard(run_path)
    threading.Thread(target=inspect, daemon=True).start()


# Output against receipt ----------------------------------------------------------------------------------------------

def png_metadata(raw):
    """What a PNG says about itself, read from the bytes alone. None if it is not a PNG."""
    if raw[:8] != PNG_SIGNATURE:
        return None
    found = {'text': {}, 'errors': [], 'width': None, 'height': None}
    at = 8
    while at + 8 <= len(raw):
        length, kind = struct.unpack('>I4s', raw[at:at + 8])
        data = raw[at + 8:at + 8 + length]
        if len(data) < length or at + 12 + length > len(raw):
            found['errors'].append(f'{kind.decode("latin1")} chunk is cut short')
            break
        crc = struct.unpack('>I', raw[at + 8 + length:at + 12 + length])[0]
        at += 12 + length
        if kind == b'IHDR' and length >= 8:
            found['width'], found['height'] = struct.unpack('>II', data[:8])
        elif kind == b'IEND':
            break
        elif kind in (b'tEXt', b'zTXt', b'iTXt'):
            if zlib.crc32(kind + data) != crc:
                found['errors'].append(f'{kind.decode()} chunk fails its checksum')
                continue
            try:
                name, _, rest = data.partition(b'\0')
                if kind == b'zTXt':
                    rest = zlib.decompressobj().decompress(rest[1:], PNG_TEXT_LIMIT)
                elif kind == b'iTXt':
                    compressed = rest[0] == 1
                    rest = rest[2:].split(b'\0', 2)[2]
                    rest = zlib.decompressobj().decompress(rest, PNG_TEXT_LIMIT) if compressed else rest
                found['text'][name.decode('latin1')] = rest.decode('utf8' if kind == b'iTXt' else 'latin1')
            except (ValueError, IndexError, zlib.error) as error:
                found['errors'].append(f'{kind.decode()} chunk cannot be read: {error}')
    return found


def graph_differences(ours, theirs):
    """Every difference between the submitted graph and the embedded one. ComfyUI's own is_changed on a node is not one, and
    only there: anything else, in the inputs too, counts."""
    cleaned = {node: {key: value for key, value in body.items() if key != 'is_changed'} if isinstance(body, dict) else body for node, body in theirs.items()}
    if not all(isinstance(body, dict) and 'class_type' in body for body in cleaned.values()):
        return ['the embedded prompt is not a node map']
    lines = diff_nodes(ours, cleaned)
    for node in set(ours) & set(cleaned):
        for key in sorted((set(ours[node]) | set(cleaned[node])) - {'class_type', 'inputs'}):
            if ours[node].get(key, '<unset>') != cleaned[node].get(key, '<unset>'):
                lines.append(f'~ node {node} {key}')
    return lines


def compare_fields(workflow, embedded, source):
    """The named fields, node by node: (checked per node, mismatches). A field missing on the far side is a mismatch."""
    checked, mismatches = {}, []
    for node, body in workflow.items():
        inputs = body.get('inputs') or {}
        names = [name for name in VERIFY_FIELDS if name in inputs]
        if 'TextEncode' in str(body.get('class_type')):
            names += [name for name, value in inputs.items() if isinstance(value, str) and name not in names]
        for name in names:
            theirs = ((embedded.get(node) or {}).get('inputs') or {}).get(name, '<unset>')
            checked.setdefault(node, []).append(name)
            if theirs != inputs[name]:
                mismatches.append({'source': source, 'node': node, 'field': name, 'receipt': describe(inputs[name]), 'png': describe(theirs)})
    return checked, mismatches


def compare_ui_workflow(workflow, embedded):
    """The workflow chunk, when there is one. The interface's format has no input names, only widget values in node order."""
    mismatches = []
    if not isinstance(embedded, dict):
        return ['the embedded workflow is not an object'], mismatches
    if 'nodes' not in embedded:
        return graph_differences(workflow, embedded) if all(isinstance(body, dict) for body in embedded.values()) else ['the embedded workflow is not a node map'], mismatches
    for ui in embedded['nodes']:
        body = workflow.get(str(ui.get('id'))) if isinstance(ui, dict) else None
        if not body or body.get('class_type') != ui.get('type'):
            continue
        values = ui.get('widgets_values')
        values = list(values.values()) if isinstance(values, dict) else values or []
        for name, value in (body.get('inputs') or {}).items():
            if (name in VERIFY_FIELDS or 'TextEncode' in str(body.get('class_type'))) and not is_link(value) and value not in values:
                mismatches.append({'source': 'workflow', 'node': str(ui.get('id')), 'field': name, 'receipt': describe(value), 'png': describe(values)})
    return [], mismatches


def verify_output(entry, record):
    result = {'node': entry.get('node'), 'ref': entry.get('ref'), 'state': 'unverifiable'}
    path = Path(str(entry.get('path') or ''))
    if not path.is_file():
        return {**result, 'state': 'missing', 'reason': f'no file at {path}'}
    raw = path.read_bytes()
    result['bytes_match_receipt'] = sha256(raw) == entry.get('sha256')
    metadata = png_metadata(raw)
    if metadata is None:
        return {**result, 'reason': 'not a PNG, so it carries no prompt to read'}
    result['chunk_errors'] = metadata['errors']
    result['workflow_chunk'] = 'workflow' in metadata['text']
    if 'prompt' not in metadata['text']:
        return {**result, 'reason': 'the PNG has no embedded prompt'}
    workflow = record.get('workflow')
    if not workflow:
        return {**result, 'reason': 'the receipt has no workflow to compare with'}
    try:
        embedded = json.loads(metadata['text']['prompt'])
    except ValueError as error:
        return {**result, 'reason': f'the embedded prompt is not JSON: {error}'}
    if not isinstance(embedded, dict) or not all(isinstance(body, dict) for body in embedded.values()):
        return {**result, 'reason': 'the embedded prompt is not a node map'}
    checked, mismatches = compare_fields(workflow, embedded, 'prompt')
    differences = graph_differences(workflow, embedded)
    seeds = record.get('seeds')
    if seeds:
        actual = seeds_of(embedded)
        if actual != seeds:
            mismatches.append({'source': 'receipt', 'node': '*', 'field': 'seeds', 'receipt': describe(seeds), 'png': describe(actual)})
    if record.get('seed') is not None:
        values = [value for per_node in seeds_of(embedded).values() for value in per_node.values()]
        if record['seed'] not in values:
            mismatches.append({'source': 'receipt', 'node': '*', 'field': 'seed', 'receipt': describe(record['seed']), 'png': describe(values)})
    if result['workflow_chunk']:
        try:
            ui_differences, ui_mismatches = compare_ui_workflow(workflow, json.loads(metadata['text']['workflow']))
        except ValueError as error:
            ui_differences, ui_mismatches = [f'the embedded workflow is not JSON: {error}'], []
        differences += [f'workflow chunk: {line}' for line in ui_differences]
        mismatches += ui_mismatches
    for side in ('width', 'height'):
        if entry.get(side) is not None and metadata[side] != entry[side]:
            mismatches.append({'source': 'png', 'node': entry.get('node'), 'field': side, 'receipt': entry[side], 'png': metadata[side]})
    if record.get('workflow_sha256') and sha256(json.dumps(workflow, sort_keys=True).encode()) != record['workflow_sha256']:
        mismatches.append({'source': 'receipt', 'node': '*', 'field': 'workflow_sha256', 'receipt': record['workflow_sha256'], 'png': 'not the hash of the receipt workflow'})
    bad = bool(mismatches or differences or not result['bytes_match_receipt'] or metadata['errors'])
    state = 'mismatch' if bad else 'consistent' if checked else 'unverifiable'
    return {**result, 'state': state, 'checked': checked, 'mismatches': mismatches, 'graph_differences': differences[:40],
            'is_changed_ignored_on': sorted(node for node, body in embedded.items() if isinstance(body, dict) and 'is_changed' in body)}


def verify_run(record):
    """Tool-measured, and apart from any verdict. Nothing is consistent by having nothing to look at."""
    outputs = [verify_output(entry, record) for entry in record.get('outputs') or []]
    states = [entry['state'] for entry in outputs]
    state = 'mismatch' if 'mismatch' in states else 'consistent' if states and all(s == 'consistent' for s in states) else 'unverifiable'
    return {'kind': 'tool_measured', 'tool': f'comfy_mcp {VERSION}', 'at': now(), 'state': state, 'outputs': outputs,
            'means': 'What ComfyUI embedded in the file against what the receipt says was submitted. It does not say what the picture shows.'}


def measured(record):
    """A completed run must not fail for want of its measurement."""
    try:
        return verify_run(record)
    except Exception as error:
        return {'kind': 'tool_measured', 'tool': f'comfy_mcp {VERSION}', 'at': now(), 'state': 'unverifiable', 'outputs': [], 'reason': f'{type(error).__name__}: {error}'}


def verdict_state(record):
    """What the latest verdict is worth. The recorded verdicts stay as written; a pass resting on no checks, or on no search for
    defects (every pass before 0.6.4), does not count."""
    verdicts = record.get('verdicts') or []
    if not verdicts:
        return 'none'
    last = verdicts[-1]
    if not last.get('passed'):
        return 'failed'
    if not last.get('checks'):
        return 'unsupported_pass'
    review = last.get('defect_review')
    if not isinstance(review, dict):
        return 'unreviewed_pass'
    return 'passed' if all(isinstance(found, dict) and found.get('acceptable') is True for found in review.get('found') or []) else 'unsupported_pass'


# Idempotency keys ----------------------------------------------------------------------------------------------------

def clean_key(args):
    key = args.get('idempotency_key')
    if key is None:
        return None
    if not isinstance(key, str) or not key.strip() or len(key) > 256:
        raise ToolError('idempotency_key must be a non-empty string of at most 256 characters')
    return key


def key_path(key):
    # Not per graph: generate_image has no graph until the key has been checked.
    return Path(a.home) / 'idempotency' / f'{sha256(key.encode())}.json'


def key_conflict(stored, request):
    """Why this call is not the one the key was first used for, or None."""
    old = stored.get('request') or {}
    if old.get('tool') != request['tool']:
        return f'it was used with {old.get("tool")}'
    if request['tool'] == 'graph_run':
        if old.get('graph') != request['graph'] or old.get('revision') != request['revision']:
            return f'it was used for graph {old.get("graph")} revision {old.get("revision")}'
        if request['new_seed']:
            return None if old.get('new_seed') else 'it was used with a fixed seed, not new_seed'
        return None if old.get('workflow_sha256') == request['workflow_sha256'] or stored.get('workflow_sha256') == request['workflow_sha256'] else f'it was used with seed {stored.get("seed", old.get("seed"))} on this revision'
    if old.get('wanted') != request['wanted']:
        return 'it was used for a different image'
    used = stored.get('seed', old.get('seed'))
    if request['seed'] is not None and used is not None and used != request['seed']:
        return f'it was used with seed {used}'
    return None


def claim_key(key, request):
    """None if this call now owns the key and may submit; the stored key if a run already answers it. Refuses a mismatch.
    A key whose holder died before naming a run is free again: the run record is written and named before anything is posted,
    so such a holder cannot have submitted."""
    path = key_path(key)
    path.parent.mkdir(exist_ok=True)
    deadline = time.time() + KEY_WAIT
    while True:
        with store_lock():
            stored = json.loads(path.read_text()) if path.exists() else None
            if stored is None or (not stored.get('run') and not owner_alive(stored.get('owner'))):
                save_record(path, {'request': request, 'owner': owner_here(), 'graph': None, 'run': None, 'created': now()})
                return None
        conflict = key_conflict(stored, request)
        if conflict:
            raise ToolError(f'idempotency_key refused: {conflict}. Nothing was submitted. Use a new key for a different job.')
        if stored.get('run'):
            return stored
        if time.time() > deadline:
            raise ToolError('idempotency_key is held by a call still preparing its run. Nothing was submitted by this call; call again with the same key.')
        time.sleep(0.1)


def name_run_on_key(key, graph, run_id, fields):
    path = key_path(key)
    with store_lock():
        stored = json.loads(path.read_text())
        stored.update(graph=graph, run=run_id, **fields)
        stored.pop('owner', None)
        save_record(path, stored)


def release_key(key):
    with store_lock():
        key_path(key).unlink(missing_ok=True)


# Settling ------------------------------------------------------------------------------------------------------------

def history_failure(status):
    failures = [m[1] for m in status.get('messages', []) if m[0] == 'execution_error']
    detail = '; '.join(f'node {f.get("node_id")} {f.get("node_type")}: {f.get("exception_type", "")} {f.get("exception_message", "").strip()}' for f in failures)
    if not detail and any(m[0] == 'execution_interrupted' for m in status.get('messages', [])):
        detail = 'interrupted'
    return detail or 'unknown failure'


def comfy_state(record):
    """Where ComfyUI has this job: (running | queued | history | absent | unreachable, prompt_id, history entry or error).
    The queue is read first: a job only moves from queue to history, so missing it there and then finding it in history is
    normal, while the other order could call a job that just finished absent."""
    ids = [value for value in (record.get('comfy_prompt_id'), record.get('client_prompt_id')) if value]

    def mine(item):
        return len(item) > 1 and (item[1] in ids or (len(item) > 3 and isinstance(item[3], dict) and item[3].get('client_id') == record.get('run')))
    try:
        jobs = json.loads(call('/queue'))
        for group, state in (('queue_running', 'running'), ('queue_pending', 'queued')):
            for item in jobs.get(group, []):
                if mine(item):
                    return state, item[1], None
        for prompt_id in ids:
            history = json.loads(call(f'/history/{prompt_id}')).get(prompt_id)
            if history:
                return 'history', prompt_id, history
        if not record.get('comfy_prompt_id'):
            # The answer to /prompt never arrived, and a ComfyUI that ignores a caller's prompt_id chose its own: client_id is the run.
            for prompt_id, history in json.loads(call(f'/history?max_items={HISTORY_SCAN}', timeout=120)).items():
                if mine(history.get('prompt') or []):
                    return 'history', prompt_id, history
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return 'unreachable', None, str(error)
    return 'absent', None, None


def settled_from_history(record, prompt_id, history):
    """What a history entry says this run came to, or None if it does not say yet."""
    status = history.get('status') or {}
    if status.get('status_str') == 'error':
        return {'status': 'failed', 'error': history_failure(status)[:1500], 'comfy_prompt_id': prompt_id}
    if not status.get('completed'):
        return None
    outputs = collect_outputs(record['graph'], record['run'], history)
    if not outputs:
        return {'status': 'no_output', 'comfy_prompt_id': prompt_id}
    cached = next((m[1].get('nodes', []) for m in status.get('messages', []) if m[0] == 'execution_cached'), [])
    return {'status': 'completed', 'comfy_prompt_id': prompt_id, 'outputs': outputs, 'cached_nodes': cached, 'verifications': [*(record.get('verifications') or []), measured({**record, 'outputs': outputs})]}


def reconcile(path):
    """Settle a record against ComfyUI: (record, whether it completed just now). Only looks; submitting is not in here."""
    record = json.loads(path.read_text())
    if record.get('status') not in UNFINISHED:
        return record, False
    state, prompt_id, detail = comfy_state(record)
    note = {'at': now(), 'comfy_state': state}
    if owner_alive(record.get('owner')):
        # A live call is still driving this run, and only it writes. Reading this as dead would invent a loss.
        return {**record, 'reconcile': note}, False
    settled = None
    if state == 'history':
        try:
            settled = settled_from_history(record, prompt_id, detail)
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
            note['error'] = f'finished, but its outputs could not be fetched yet: {error}'
    elif state == 'absent':
        note['reason'] = 'Not in /queue or /history: it never arrived, was lost in a ComfyUI restart, or finished and was forgotten. It was not submitted again.'
    elif state == 'unreachable':
        note['reason'] = f'ComfyUI did not answer: {detail}'

    def apply(current):
        if current.get('status') not in UNFINISHED:
            return
        current.pop('owner', None)
        current['reconcile'] = note
        if prompt_id:
            current['comfy_prompt_id'] = prompt_id
        if settled:
            current.update(settled, finished=now(), settled_by='reconcile')
        elif state in ('running', 'queued'):
            if current['status'] in ('submitting', 'unknown', 'lost'):
                current['status'] = 'submitted'
        elif current['status'] in ('submitting', 'submitted'):
            current['status'] = 'unknown'
    record = update_record(path, apply)
    return record, bool(settled) and record.get('status') == 'completed'


def run_file(graph, run):
    if not NAME.match(str(run)):
        raise ToolError(f'bad run id: {run}')
    return graph_dir(graph) / 'runs' / f'{run}.json'


def run_view(graph, run, previews, replayed=False):
    path = run_file(graph, run)
    if not path.exists():
        if replayed:
            raise ToolError(f'idempotency_key names run {run} of graph {graph}, whose record is gone. Nothing was submitted. Use a new key after looking into it.')
        raise ToolError(f'no run {run} on graph {graph}')
    record, completed_now = reconcile(path)
    if any(model_due(entry) for entry in record.get('models') or []):
        start_model_inspection(path)
    body = {key: value for key, value in with_derived_seed(record).items() if key != 'workflow'}
    comfy = (record.get('reconcile') or {}).get('comfy_state')
    if record.get('status') in UNFINISHED and comfy in ('running', 'queued'):
        body['status'] = comfy
    elif record.get('status') == 'timeout' and comfy == 'absent':
        body['status'] = 'lost'
    body['verdict_state'] = verdict_state(record)
    if replayed:
        body['idempotent_replay'] = True
        if record.get('status') in UNFINISHED:
            body['note'] = f'Already submitted once, and not submitted again. Follow it with run_status, graph "{graph}", run "{run}".'
    if completed_now or (replayed and record.get('status') == 'completed'):
        views = [preview(entry['path']) for entry in (record.get('outputs') or [])[:previews] if entry['path'].rsplit('.', 1)[-1].lower() in ('png', 'jpg', 'jpeg', 'webp', 'tif', 'tiff')]
        return body, views
    return (body, []) if replayed else body


def sweep():
    """At start: every run a dead server left unfinished, settled in the background. stdout belongs to MCP."""
    for path in sorted((Path(a.home) / 'graphs').glob('*/runs/*.json')):
        try:
            record = json.loads(path.read_text())
            if record.get('status') in UNFINISHED and not owner_alive(record.get('owner')):
                reconcile(path)
                record = json.loads(path.read_text())
            if any(model_due(entry) for entry in record.get('models') or []) and not owner_alive(record.get('owner')):
                start_model_inspection(path)
        except Exception as error:
            print(f'comfy: settling {path}: {error}', file=sys.stderr)


def run_graph(graph, revision, seed, new_seed, session, previews, intent, key=None, claimed=False, inputs=None, submitted=None, timeout_s=None, cancel_on_timeout=False):
    record = load_revision(graph, revision)
    nodes = copy.deepcopy(record['nodes'])
    if new_seed:
        seed = random.randrange(2**48)
    if seed is not None:
        for body in nodes.values():
            for name in ('seed', 'noise_seed'):
                if name in body.get('inputs', {}) and not is_link(body['inputs'][name]):
                    body['inputs'][name] = int(seed)
    digest = sha256(json.dumps(nodes, sort_keys=True).encode())
    if key and not claimed:
        existing = claim_key(key, {'tool': 'graph_run', 'graph': graph, 'revision': record['revision'], 'new_seed': bool(new_seed), 'workflow_sha256': digest})
        if existing:
            return run_view(existing['graph'], existing['run'], previews, replayed=True)
    runs = graph_dir(graph) / 'runs'
    run_id = f'{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:6]}'
    seeds = seed_fields(seeds_of(nodes))
    receipt = {'run': run_id, 'graph': graph, 'revision': record['revision'], 'intent': intent, **seeds, 'session': session, 'started': now(), 'workflow_sha256': digest,
               'backend': 'ComfyUI on V100', 'status': 'submitting', 'client_prompt_id': str(uuid.uuid4()), 'tool_version': VERSION, 'models': models_named(nodes), 'owner': owner_here()}
    if inputs:
        # What the references were before ComfyUI's input folder: the file each came from and its hash.
        receipt['inputs'] = inputs
    if option('device_uuid'):
        receipt['worker'] = {'device_uuid': option('device_uuid'), 'device_host': option('device_host') or 'local'}
    if seed is not None and int(seed) != seeds['seed']:
        receipt['seed_requested'] = int(seed)
    if key:
        receipt['idempotency_key'] = key
    path = runs / f'{run_id}.json'
    started = time.time()

    def save():
        with store_lock():
            current = json.loads(path.read_text()) if path.exists() else {}
            # Hashes and verdicts arrive in the file from elsewhere while this call runs.
            receipt['models'] = current.get('models', receipt['models'])
            merged = {**current, **receipt, 'workflow': nodes}
            if 'owner' not in receipt:
                merged.pop('owner', None)
            save_record(path, merged)

    sampler = None

    def finish(status, **extra):
        receipt.update(status=status, seconds=round(time.time() - started, 1), finished=now(), **extra)
        if sampler is not None:
            receipt['device'] = sampler.stop()
        receipt.pop('owner', None)
        save()

    try:
        runs.mkdir(exist_ok=True)
        fsync_dir(runs.parent)
        save()
        if key:
            name_run_on_key(key, graph, run_id, {'seed': seeds['seed'], 'workflow_sha256': digest})
    except Exception:
        if key:
            release_key(key)
        raise
    start_model_inspection(path)
    limit = min(JOB_TIMEOUT, float(timeout_s)) if timeout_s else JOB_TIMEOUT
    try:
        try:
            check_device()
        except ToolError as error:
            finish('refused', error=str(error)[:1500])
            raise
        sampler = VramSampler()
        try:
            prompt_id = json.loads(call('/prompt', {'prompt': nodes, 'client_id': run_id, 'prompt_id': receipt['client_prompt_id']}))['prompt_id']
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf8', 'replace')
            try:
                parsed = json.loads(detail)
                messages = [parsed.get('error', {}).get('message', '')]
                for node, value in parsed.get('node_errors', {}).items():
                    for item in value.get('errors', []):
                        messages.append(f'node {node} {value.get("class_type")}: {item.get("message")} {item.get("details", "")}'.strip())
                detail = '; '.join(m for m in messages if m)
            except ValueError:
                pass
            finish('refused', error=detail[:1500])
            raise ToolError(f'ComfyUI refused revision {record["revision"]}: {detail[:1500]}. Run {run_id}.')
        except urllib.error.URLError as error:
            if not isinstance(error.reason, TimeoutError):
                finish('unreachable', error=str(error))
                raise ToolError(f'ComfyUI is not reachable at {a.url}: {error}')
            finish('unknown', error=str(error))
            raise ToolError(f'ComfyUI did not answer, and may have the job. Do not run it again blind: check run_status, graph "{graph}", run "{run_id}".')
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
            # It connected, then the answer was lost: the job may well be in ComfyUI's queue.
            finish('unknown', error=f'{type(error).__name__}: {error}')
            raise ToolError(f'ComfyUI took the request but its answer was lost, so it may have the job. Do not run it again blind: check run_status, graph "{graph}", run "{run_id}".')
        receipt.update(status='submitted', comfy_prompt_id=prompt_id)
        save()
        if submitted is not None:
            # wait false: the caller returns now; this thread keeps the owner and drives the run to its end
            submitted['receipt'] = {k: v for k, v in receipt.items() if k != 'owner'}
            submitted['event'].set()
        last_known = time.time()
        last_report = 0.0
        began_running = None
        while True:
            if cancelled():
                finish('cancelled', comfy_prompt_id=prompt_id, cancel=cancel_job(prompt_id))
                raise ToolError(f'Cancelled. Run {run_id}.')
            try:
                history = json.loads(call(f'/history/{prompt_id}')).get(prompt_id)
                status = (history or {}).get('status') or {}
                if status.get('status_str') == 'error':
                    detail = history_failure(status)
                    # whatever failed (out of memory most of all), the next job should not inherit what it left loaded
                    finish('failed', error=detail[:1500], comfy_prompt_id=prompt_id, vram_released=release_vram(f'after failed run {run_id}'))
                    raise ToolError(f'Failed at {detail[:1500]}. Run {run_id}, revision {record["revision"]}.')
                if status.get('completed'):
                    break
                known, running = known_to_comfy(prompt_id)
                if known:
                    last_known = time.time()
                if running and began_running is None:
                    began_running = time.time()
                if time.time() - last_report >= PROGRESS_EVERY:
                    last_report = time.time()
                    report(f'rendering on the V100, {int(time.time() - began_running)}s' if running else f'queued behind other image jobs, {int(time.time() - started)}s')
            except (urllib.error.URLError, OSError):
                pass
            if time.time() - last_known > LOST_AFTER:
                finish('lost', comfy_prompt_id=prompt_id)
                raise ToolError(f'ComfyUI lost the job, probably in a restart or a dropped tunnel. Nothing was saved. Check run_status, graph "{graph}", run "{run_id}", before running it again.')
            if time.time() - started > limit:
                if cancel_on_timeout:
                    finish('cancelled', comfy_prompt_id=prompt_id, cancel_reason=f'timeout after {limit:g}s', cancel=cancel_job(prompt_id))
                    raise ToolError(f'Not finished after {limit:g}s: cancelled in ComfyUI as asked (cancel_on_timeout). Run {run_id}.')
                finish('timeout', comfy_prompt_id=prompt_id)
                raise ToolError(f'Not finished after {limit:g}s; ComfyUI keeps working on it. Check with run_status, graph "{graph}", run "{run_id}".')
            time.sleep(1)
        outputs = collect_outputs(graph, run_id, history)
        if not outputs:
            finish('no_output', comfy_prompt_id=prompt_id)
            raise ToolError(f'The graph ran but saved nothing. Add a SaveImage or SaveVideo node. Run {run_id}.')
        messages = (history.get('status') or {}).get('messages', [])
        cached = next((m[1].get('nodes', []) for m in messages if m[0] == 'execution_cached'), [])
        finish('completed', comfy_prompt_id=prompt_id, outputs=outputs, queue_wait_s=round((began_running or started) - started, 1), cached_nodes=cached, verifications=[measured({**receipt, 'outputs': outputs, 'workflow': nodes})])
        schedule_idle_release()
    finally:
        if sampler is not None and 'device' not in receipt:
            receipt['device'] = sampler.stop()
        if 'owner' in receipt:
            # Failed some other way, its job possibly still in ComfyUI. Give the record up, so a status call may settle it.
            update_record(path, lambda current: current.pop('owner', None))
    views = []
    for entry in outputs[:previews]:
        if entry['path'].rsplit('.', 1)[-1].lower() in ('png', 'jpg', 'jpeg', 'webp', 'tif', 'tiff'):
            views.append(preview(entry['path']))
    return receipt, views


# The image worker: async runs, the device, memory ----------------------------------------------------------------------

def launch(target, wait):
    """Run target(submitted) here (wait) or on its own thread, returning once ComfyUI holds the job. The thread keeps the
    run's owner and drives it to its end as a waiting call would; if this server dies first, run_status settles it."""
    if wait or wait is None:
        return target(None)
    submitted = {'event': threading.Event()}

    def body():
        cancel_of_thread.event = submitted['cancel'] = threading.Event()
        try:
            submitted['result'] = target(submitted)
        except Exception as error:
            submitted['error'] = error
        finally:
            submitted['event'].set()
    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    submitted['event'].wait()
    if 'receipt' not in submitted:
        # it ended before ComfyUI held it: refused, unreachable, or answered from an idempotency key
        if 'error' in submitted:
            raise submitted['error']
        return submitted['result']
    receipt = submitted['receipt']
    async_runs[receipt['run']] = (submitted['cancel'], thread)
    return {**receipt, 'status': 'submitted', 'waiting': False,
            'next': f'run_status with graph "{receipt["graph"]}" and run "{receipt["run"]}" returns it when done; run_cancel stops it.'}, []


def option(name, default=None):
    """An option of this server, with its default when the caller built `a` without it (an embedding, the tests)."""
    return getattr(a, name, default)


def device_ask(words, timeout=20):
    """A fixed read-only command on the device's host (over ssh when that is another machine): its stdout."""
    argv = [*SSH, option('device_host'), ' '.join(shlex.quote(w) for w in words)] if option('device_host') else list(words)
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        raise ToolError(f'{words[0]} on {option('device_host') or "this host"}: exit {done.returncode} {done.stderr.strip()[:200]}')
    return done.stdout


def device_state():
    """The configured GPU as its host sees it, by UUID: name, compute capability, memory, utilisation, the processes
    on it and whether ComfyUI is one of them. None when no device is configured."""
    if not option('device_uuid'):
        return None
    rows = [line.split(', ') for line in device_ask(GPU_QUERY).strip().splitlines() if line.strip()]
    gpu = next((r for r in rows if r[0] == option('device_uuid')), None)
    if gpu is None:
        return {'uuid': option('device_uuid'), 'host': option('device_host') or 'local', 'present': False, 'gpus_seen': [r[0] for r in rows]}
    apps = [line.split(', ') for line in device_ask(GPU_APPS).strip().splitlines() if line.strip()]
    pids = [int(r[1]) for r in apps if r[0] == option('device_uuid')]
    commands = {}
    if pids:
        for line in device_ask(('ps', '-o', 'pid=,args=', '-p', ','.join(map(str, pids)))).splitlines():
            pid, _, command = line.strip().partition(' ')
            commands[int(pid)] = command.strip()[:200]
    processes = [{'pid': pid, 'command': commands.get(pid), 'used_mib': next(int(r[2]) for r in apps if int(r[1]) == pid)} for pid in pids]
    return {'uuid': option('device_uuid'), 'host': option('device_host') or 'local', 'present': True, 'name': gpu[1], 'compute_capability': gpu[2],
            'memory_used_mib': int(gpu[3]), 'memory_total_mib': int(gpu[4]), 'utilization_pct': int(gpu[5]), 'processes': processes,
            'comfyui_on_device': any('main.py' in (p['command'] or '') for p in processes),
            'others_mib': sum(p['used_mib'] for p in processes if 'main.py' not in (p['command'] or ''))}


def check_device():
    """Before a job: ComfyUI is on the configured GPU (by UUID, not by index), and nothing else holds so much of it that
    this worker's budget does not fit. Refuses otherwise: a job waits or fails, it never runs somewhere else."""
    if not option('device_uuid'):
        return None
    seen = device_checked.get('state')
    if not seen or time.time() - device_checked.get('at', 0) > DEVICE_CHECK_TTL:
        try:
            seen = device_state()
        except (ToolError, OSError, subprocess.TimeoutExpired) as error:
            raise ToolError(f'DEVICE_UNVERIFIED: cannot see GPU {option('device_uuid')} on {option('device_host') or "this host"} ({error}). Nothing was submitted.')
        device_checked.update(state=seen, at=time.time())
    if not seen['present']:
        raise ToolError(f'DEVICE_MISMATCH: GPU {option('device_uuid')} is not on {seen["host"]} (it has {seen["gpus_seen"]}). Nothing was submitted.')
    if not seen['comfyui_on_device']:
        device_checked.clear()
        raise ToolError(f'DEVICE_MISMATCH: ComfyUI is not running on GPU {option('device_uuid')} ({seen["name"]}); processes there: {seen["processes"]}. Nothing was submitted.')
    if seen['memory_total_mib'] - seen['others_mib'] < option('vram_budget_mib', 14336):
        device_checked.clear()
        raise ToolError(f'DEVICE_BUSY: other processes hold {seen["others_mib"]} MiB of {seen["name"]}; this worker needs {option('vram_budget_mib', 14336)} MiB. Nothing was submitted; try again when it is free.')
    return seen


class VramSampler:
    """The device's memory and utilisation every half second from its host's nvidia-smi by UUID, while a run is in
    ComfyUI: before, peak, after. Nothing when no device is configured; measured false when its host did not answer."""

    def __init__(self):
        self.samples, self.process = [], None
        if not option('device_uuid'):
            return
        words = ('nvidia-smi', '--query-gpu=memory.used,utilization.gpu', '--format=csv,noheader,nounits', '-i', option('device_uuid'), '-lms', '500')
        argv = [*SSH, option('device_host'), ' '.join(shlex.quote(w) for w in words)] if option('device_host') else list(words)
        try:
            self.process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        except OSError:
            return
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.process.stdout:
            try:
                used, busy = (int(v) for v in line.strip().split(', '))
            except ValueError:
                continue
            self.samples.append((time.time(), used, busy))

    def stop(self):
        if self.process:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.reader.join(timeout=2)
            self.process.stdout.close()
            self.process = None
        if not option('device_uuid'):
            return None
        if not self.samples:
            return {'uuid': option('device_uuid'), 'measured': False}
        used = [m for _, m, _ in self.samples]
        return {'uuid': option('device_uuid'), 'host': option('device_host') or 'local', 'measured': True, 'samples': len(used), 'vram_before_mib': used[0],
                'vram_peak_mib': max(used), 'vram_after_mib': used[-1], 'utilization_peak_pct': max(b for _, _, b in self.samples),
                'over_budget': max(used) > option('vram_budget_mib', 14336), 'window': 'from submit to the end of this call; a job queued ahead counts too'}


def release_vram(why):
    """ComfyUI unloads its models and frees cached memory (POST /free); the device's memory after it, when known."""
    try:
        call('/free', {'unload_models': True, 'free_memory': True})
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        return {'released': False, 'why': why, 'error': str(error)[:200]}
    after = None
    if option('device_uuid'):
        time.sleep(1.5)
        try:
            after = device_state().get('memory_used_mib')
        except (ToolError, OSError, subprocess.TimeoutExpired, AttributeError):
            pass
    last_release.update(at=now(), why=why, device_after_mib=after)
    return {'released': True, 'why': why, 'at': last_release['at'], 'device_after_mib': after}


def schedule_idle_release():
    """After the last run of this server settles, the models stay loaded for the next job, then ComfyUI is asked to unload
    them if nothing is queued: the 16 GB card does not keep every model resident while nobody is using it."""
    global idle_timer
    if not option('idle_release_s', 0) or a.call:
        return

    def fire():
        try:
            jobs = json.loads(call('/queue'))
            busy = jobs.get('queue_running') or jobs.get('queue_pending') or any(t.is_alive() for _, t in async_runs.values())
            if not busy:
                print(f'comfy: {json.dumps(release_vram(f"idle {option('idle_release_s', 0)}s"))}', file=sys.stderr)
        except Exception as error:
            print(f'comfy: idle release: {error}', file=sys.stderr)
    with idle_lock:
        if idle_timer is not None:
            idle_timer.cancel()
        idle_timer = threading.Timer(option('idle_release_s', 0), fire)
        idle_timer.daemon = True
        idle_timer.start()


def previous_outputs(graph, current):
    runs = sorted(p for p in (graph_dir(graph) / 'runs').glob('*.json') if p.stem != current)
    for path in reversed(runs):
        old = json.loads(path.read_text())
        if old.get('status') == 'completed':
            return {entry['node']: entry['path'] for entry in old.get('outputs', [])}
    return {}


# Tools ---------------------------------------------------------------------------------------------------------------

def tool_nodes(args, _):
    info = object_info()
    if args.get('name'):
        body = info.get(args['name'])
        if not body:
            raise ToolError(f'no node named {args["name"]}. Search with query.')
        inputs = {}
        for group in ('required', 'optional'):
            for name, spec in body.get('input', {}).get(group, {}).items():
                kind = spec[0]
                options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
                inputs[name] = {'required': group == 'required', 'type': kind if isinstance(kind, str) else f'choice of {kind[:60]}', **{k: v for k, v in options.items() if k in ('default', 'min', 'max', 'tooltip')}}
        return {'name': args['name'], 'category': body.get('category'), 'description': body.get('description'), 'inputs': inputs, 'outputs': body.get('output'), 'output_names': body.get('output_name')}
    words = str(args.get('query', '')).lower().split()
    found = []
    for name, body in info.items():
        if body.get('api_node') or str(body.get('category', '')).startswith('api node'):
            continue
        text = f'{name} {body.get("display_name", "")} {body.get("category", "")} {body.get("description", "")}'.lower()
        if all(word in text for word in words):
            found.append({'name': name, 'category': body.get('category'), 'about': str(body.get('description') or '')[:100]})
    return {'count': len(found), 'nodes': found[:int(args.get('limit', 40))]}


def tool_models(args, _):
    if args.get('folder'):
        return {'folder': args['folder'], 'files': json.loads(call('/models/' + urllib.parse.quote(args['folder'])))}
    listing = {}
    for folder in json.loads(call('/models')):
        files = json.loads(call('/models/' + urllib.parse.quote(folder)))
        if files:
            listing[folder] = files
    return {'installed': listing, 'note': 'Only these models exist on the V100. Klein INT8 is the FLUX 3 model in use.'}


def tool_upload(args, _):
    return upload_file(args['path'])


def sizes(args):
    width, height = int(args.get('width', a.width)), int(args.get('height', a.height))
    if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
        raise ToolError(f'width and height must be {MIN_SIDE} to {MAX_SIDE}')
    return width - width % 16, height - height % 16


def new_graph(name, intent, nodes, session):
    base = re.sub(r'[^A-Za-z0-9_-]+', '-', str(name or 'graph')).strip('-')[:40] or 'graph'
    graph = f'{base}-{uuid.uuid4().hex[:6]}'
    path = Path(a.home) / 'graphs' / graph / 'revisions'
    path.mkdir(parents=True)
    return save_revision(graph, nodes, intent, [{'op': 'create'}], diff_nodes({}, nodes), session, 0)


def reference_size(args):
    """The megapixels each reference is resized to before the model reads it (1.0 unless asked): a reference bigger
    than the picture being made costs its own size in time and memory on every step."""
    value = float(args.get('reference_megapixels', 1.0))
    if not 0.05 <= value <= 4:
        raise ToolError('reference_megapixels must be 0.05 to 4')
    return value


def sized(wanted, args):
    """wanted, with the reference size when it is not the default: what an idempotency key was claimed for."""
    return wanted if reference_size(args) == 1.0 else {**wanted, 'reference_megapixels': reference_size(args)}


def klein_from_args(args, with_inputs=False):
    prompt = str(args.get('prompt', '')).strip()
    if not prompt:
        raise ToolError('prompt is empty')
    width, height = sizes(args)
    steps = int(args.get('steps', 16))
    alpha = float(args.get('alpha', 16.0))
    if not 1 <= steps <= 64:
        raise ToolError('steps must be 1 to 64')
    if alpha <= 1:
        raise ToolError('alpha must be above 1')
    references = list(args.get('references') or [])
    if len(references) > MAX_REFERENCES:
        raise ToolError(f'at most {MAX_REFERENCES} references')
    seed = args.get('seed')
    seed = random.randrange(2**48) if seed is None else int(seed)
    uploads = [upload_file(str(value)) for value in references]
    nodes = klein_graph(prompt, width, height, steps, alpha, seed, [u['input_name'] for u in uploads], reference_size(args))
    return (nodes, uploads) if with_inputs else nodes


def tool_graph_new(args, session):
    problems = Problems()
    intent = str(args.get('intent') or '').strip()
    if not intent:
        problems.add('intent', 'missing.', 'say why this graph exists.')
    nodes = args.get('graph') or klein_from_args(args)
    if not isinstance(nodes, dict):
        problems.add('graph', 'must be a ComfyUI API-format node map {"1": {"class_type": ..., "inputs": {...}}}.', 'send a map, or leave it out for Klein.')
        nodes = {}
    nodes = {str(node): body for node, body in nodes.items()}
    for problem in validate(nodes):
        problems.add('graph', problem, 'use the nodes tool for classes and inputs.')
    problems.raise_if_any('GRAPH_INVALID')
    record = new_graph(args.get('name'), intent, nodes, session)
    return {'graph': record['graph'], 'revision': 1, 'nodes': summary(nodes)}


def summary(nodes):
    return {node: {'class': body['class_type'], 'inputs': {k: (v if is_link(v) or len(json.dumps(v)) < 120 else json.dumps(v, ensure_ascii=False)[:117] + '...') for k, v in body.get('inputs', {}).items()}} for node, body in nodes.items()}


def tool_graph_show(args, _):
    record = load_revision(args['graph'], args.get('revision'))
    return {'graph': args['graph'], 'revision': record['revision'], 'head': head_of(args['graph']), 'intent': record['intent'], 'nodes': summary(record['nodes']) if not args.get('full') else record['nodes']}


def tool_graph_edit(args, session):
    graph = args['graph']
    problems = Problems()
    intent = str(args.get('intent') or '').strip()
    if not intent:
        problems.add('intent', 'missing.', 'say why this change is being made: the defect or goal.')
    head = head_of(graph)
    expected = args.get('expected_revision')
    if not isinstance(expected, int) or isinstance(expected, bool) or expected != head:
        problems.add('expected_revision', f'is {expected!r} but the head is {head}: the graph changed since you looked, or it was not given.',
                     f'look at revision {head} with graph_show, then send expected_revision {head}.')
    record = load_revision(graph, head)
    ops = args.get('ops') or []
    if not isinstance(ops, list) or not ops:
        problems.add('ops', 'empty or not a list.', 'send at least one op.')
        ops = []
    nodes = apply_ops(record['nodes'], ops, problems)
    if not problems.items:
        for problem in validate(nodes):
            problems.add('result', problem, 'the edit would leave the graph invalid; change the ops.')
    problems.raise_if_any('GRAPH_EDIT_INVALID', [f'op shapes: {OP_SHAPES}'])
    diff = diff_nodes(record['nodes'], nodes)
    if not diff:
        raise ToolError('Those ops change nothing; nothing was saved.', code='NO_CHANGE', retry='The same call again changes nothing either.')
    saved = save_revision(graph, nodes, intent, ops, diff, session, head)
    return {'graph': graph, 'revision': saved['revision'], 'parent': head, 'changed': diff}


def tool_graph_run(args, session):
    views_wanted = int(args.get('previews', 2))
    check_device()
    receipt, views = launch(lambda submitted: run_graph(args['graph'], args.get('revision'), args.get('seed'), bool(args.get('new_seed')), session, views_wanted, args.get('intent'),
                                                        key=clean_key(args), submitted=submitted, timeout_s=args.get('timeout_s'), cancel_on_timeout=bool(args.get('cancel_on_timeout'))),
                            args.get('wait', True))
    return {**receipt, 'next': next_step(args['graph'], load_revision(args['graph'], args.get('revision'))['nodes'])}, views


def tool_run_status(args, _):
    """A run that outlived its call (a huge image, or a server that died) can be picked up here, without running it again."""
    return run_view(args['graph'], args['run'], int(args.get('previews', 1)))


def tool_run_verify(args, _):
    """Read the output files back and write what they say into the run record. Touches nothing else."""
    path = run_file(args['graph'], args['run'])
    if not path.exists():
        raise ToolError(f'no run {args["run"]} on graph {args["graph"]}')
    result = verify_run(json.loads(path.read_text()))
    update_record(path, lambda record: record.setdefault('verifications', []).append(result))
    return {'run': args['run'], 'graph': args['graph'], 'verification': result}


def next_step(graph, nodes):
    """How to change one thing in what was just run, so the next attempt edits this graph instead of starting a new one."""
    roles = {'CLIPTextEncode': 'prompt text', 'EmptyFlux2LatentImage': 'width, height', 'KSampler': 'seed, steps', 'LoadImage': 'reference image'}
    known = {node: roles[body['class_type']] for node, body in nodes.items() if body['class_type'] in roles and not (body['class_type'] == 'CLIPTextEncode' and body['inputs'].get('text') == '')}
    return {'to_fix_a_defect': f'graph_edit with graph "{graph}" and the revision above, then graph_run. Keep the seed to see only your change. Record what you saw with run_verdict.', 'nodes': known}


def tool_generate(args, session):
    intent = str(args.get('intent') or args.get('prompt') or '')[:300]
    key = clean_key(args)
    if key:
        # Before the graph: a retry must leave no second graph behind either.
        width, height = sizes(args)
        wanted = {'prompt': str(args.get('prompt', '')).strip(), 'width': width, 'height': height, 'steps': int(args.get('steps', 16)), 'alpha': float(args.get('alpha', 16.0)), 'references': [str(value) for value in args.get('references') or []]}
        seed = None if args.get('seed') is None else int(args['seed'])
        existing = claim_key(key, {'tool': 'generate_image', 'wanted': sized(wanted, args), 'seed': seed})
        if existing:
            receipt, views = run_view(existing['graph'], existing['run'], 1, replayed=True)
            return {**receipt, 'next': next_step(existing['graph'], load_revision(existing['graph'])['nodes'])}, views
    try:
        check_device()
        nodes, inputs = klein_from_args(args, with_inputs=True)
        record = new_graph(args.get('name') or 'image', intent, nodes, session)
    except Exception:
        if key:
            release_key(key)
        raise
    outcome = launch(lambda submitted: run_graph(record['graph'], None, None, False, session, 1, intent, key=key, claimed=bool(key), inputs=inputs, submitted=submitted,
                                                 timeout_s=args.get('timeout_s'), cancel_on_timeout=bool(args.get('cancel_on_timeout'))), args.get('wait', True))
    receipt, views = outcome
    return {**receipt, 'next': next_step(record['graph'], record['nodes'])}, views


def tool_capabilities(args, _):
    """What this worker can do, measured now: ComfyUI's version and devices, the GPU it must be on by UUID, the queue,
    installed models, the operations the installed nodes and models allow, limits and policy."""
    stats = json.loads(call('/system_stats'))
    jobs = json.loads(call('/queue'))
    info = object_info()

    def choices(node, name):
        spec = info.get(node, {}).get('input', {}).get('required', {}).get(name)
        return spec[0] if spec and isinstance(spec[0], list) else []
    models = {'unet': choices('UNETLoader', 'unet_name'), 'text_encoder': choices('CLIPLoader', 'clip_name'), 'vae': choices('VAELoader', 'vae_name')}
    klein = UNET in models['unet'] and TEXT_ENCODER in models['text_encoder'] and VAE in models['vae']
    device, problem = None, None
    try:
        device = device_state()
    except (ToolError, OSError, subprocess.TimeoutExpired) as error:
        problem = str(error)[:300]
    system = stats.get('system') or {}
    return {
        'worker': 'image', 'backend': 'ComfyUI', 'tool_version': VERSION, 'url': a.url,
        'comfyui': {'version': system.get('comfyui_version'), 'pytorch': system.get('pytorch_version'), 'python': (system.get('python_version') or '').split(' ')[0],
                    'devices': [{k: d.get(k) for k in ('name', 'type', 'index', 'vram_total', 'vram_free')} for d in stats.get('devices') or []]},
        'device': device, 'device_problem': problem,
        'device_ok': None if not option('device_uuid') else bool(device and device.get('present') and device.get('comfyui_on_device')),
        'queue': {'running': len(jobs.get('queue_running') or []), 'pending': len(jobs.get('queue_pending') or [])},
        'models': models,
        'operations': {'generate': klein, 'edit': klein and 'ReferenceMultiLatent' in info, 'reference_compose': klein and 'ReferenceMultiLatent' in info,
                       'keyframes': klein, 'img2img': klein and 'VAEEncode' in info and 'LoadImage' in info,
                       'inpaint_mask': klein and all(n in info for n in ('VAEEncode', 'LoadImage', 'LoadImageMask', 'SetLatentNoiseMask')),
                       'references': MAX_REFERENCES if klein and 'ReferenceMultiLatent' in info else 0,
                       # geometry control needs a control model for this network; none counts until one is installed
                       'depth_conditioning': False, 'normal_conditioning': False, 'async': True, 'cancel': True, 'video': False},
        'geometry_control': {'controlnet_models': choices('ControlNetLoader', 'control_net_name'),
                             'note': 'Klein here has no ControlNet or model patch for depth or normals: geometry reaches it only through the input picture (reprojection, masks, clay references).'},
        'workflow': {'name': 'FLUX 3 Image Klein', 'unet': UNET, 'text_encoder': TEXT_ENCODER, 'vae': VAE,
                     'graph_sha256': sha256(json.dumps(klein_graph('', 1024, 1024, 16, 16.0, 0, []), sort_keys=True).encode())},
        'limits': {'side': [MIN_SIDE, MAX_SIDE], 'multiple_of': 16, 'steps': [1, 64], 'references': MAX_REFERENCES, 'candidates': MAX_CANDIDATES, 'job_timeout_s': JOB_TIMEOUT},
        'policy': {'paid_api_nodes': 'refused', 'api_nodes_installed': sum(1 for v in info.values() if v.get('api_node')),
                   'vram_budget_mib': option('vram_budget_mib', 14336), 'idle_release_s': option('idle_release_s', 0), 'last_release': last_release or None},
    }


def tool_run_cancel(args, _):
    """Stop a run: taken off ComfyUI's queue, or interrupted if it is the one on the GPU; its record says cancelled."""
    path = run_file(args['graph'], args['run'])
    if not path.exists():
        raise ToolError(f'no run {args["run"]} on graph {args["graph"]}')
    record = json.loads(path.read_text())
    if record.get('status') not in UNFINISHED:
        return {'run': record['run'], 'graph': record['graph'], 'status': record['status'], 'note': 'already ended: nothing to cancel'}
    driving = async_runs.get(record['run'])
    if driving and driving[1].is_alive():
        driving[0].set()                     # the thread driving it cancels it in ComfyUI and writes the record
        driving[1].join(timeout=15)
    else:
        seen = [cancel_job(p) for p in dict.fromkeys(v for v in (record.get('comfy_prompt_id'), record.get('client_prompt_id')) if v)]
        if not owner_alive(record.get('owner')):
            def cancel(current):
                if current.get('status') in UNFINISHED:
                    current.pop('owner', None)
                    current.update(status='cancelled', finished=now(), cancel_reason=str(args.get('reason') or 'run_cancel')[:300], cancel=seen[0] if seen else None)
            update_record(path, cancel)
    record = json.loads(path.read_text())
    state, _, _ = comfy_state(record)
    return {'run': record['run'], 'graph': record['graph'], 'status': record.get('status'), 'comfy_state_now': state,
            'note': 'ComfyUI no longer has it.' if state in ('history', 'absent') else f'ComfyUI still shows it {state}; run_status follows it.'}


def tool_keyframes(args, session):
    """Several candidates for one keyframe: one graph from the prompt and references, one run per seed (seed, seed+1, …),
    queued together. With an idempotency_key a retry makes no second graph and submits no candidate twice."""
    count = int(args.get('count', 2))
    if not 1 <= count <= MAX_CANDIDATES:
        raise ToolError(f'count must be 1 to {MAX_CANDIDATES}')
    intent = str(args.get('intent') or args.get('prompt') or '')[:300]
    key = clean_key(args)
    width, height = sizes(args)
    base = int(args['seed']) if args.get('seed') is not None else random.randrange(2**48 - MAX_CANDIDATES)
    graph = None
    if key:
        wanted = {'prompt': str(args.get('prompt', '')).strip(), 'width': width, 'height': height, 'steps': int(args.get('steps', 16)), 'alpha': float(args.get('alpha', 16.0)),
                  'references': [str(v) for v in args.get('references') or []], 'count': count}
        existing = claim_key(key, {'tool': 'keyframes', 'wanted': sized(wanted, args), 'seed': base if args.get('seed') is not None else None})
        if existing:
            graph, base = existing['graph'], existing['seed']
    inputs = None
    if graph is None:
        try:
            nodes, inputs = klein_from_args({**args, 'seed': base}, with_inputs=True)
            graph = new_graph(args.get('name') or 'keyframe', intent, nodes, session)['graph']
            if key:
                name_run_on_key(key, graph, f'keyframes-{graph}', {'seed': base, 'inputs': inputs})
        except Exception:
            if key:
                release_key(key)
            raise
    else:
        inputs = json.loads(key_path(key).read_text()).get('inputs')
    runs = []
    for index in range(count):
        sub = f'{key}#{index}' if key else None
        receipt, _ = launch(lambda submitted, seed=base + index, sub=sub: run_graph(graph, 1, seed, False, session, 1, intent, key=sub, inputs=inputs, submitted=submitted,
                                                                                  timeout_s=args.get('timeout_s'), cancel_on_timeout=bool(args.get('cancel_on_timeout'))), False)
        runs.append(receipt)
    if args.get('wait', True):
        for receipt in runs:
            driving = async_runs.get(receipt['run'])
            if driving:
                driving[1].join(timeout=JOB_TIMEOUT + 60)
        runs = [run_view(graph, r['run'], 0) for r in runs]
        runs = [r[0] if isinstance(r, tuple) else r for r in runs]
    views = [preview(o['path']) for r in runs for o in (r.get('outputs') or [])[:1] if r.get('status') == 'completed']
    peaks = [r['device']['vram_peak_mib'] for r in runs if (r.get('device') or {}).get('measured')]
    return {'graph': graph, 'revision': 1, 'intent': intent, 'seeds': [base + i for i in range(count)], 'inputs': inputs,
            'candidates': [{k: r.get(k) for k in ('run', 'status', 'seed', 'seconds', 'outputs', 'device', 'error', 'idempotent_replay')} for r in runs],
            'vram_peak_mib': max(peaks) if peaks else None,
            'next': 'Pick a candidate by looking at it (read its ref); record the choice with run_verdict. run_status follows a candidate still running.'}, views


def png_size(value, what):
    raw = resolve_file(value).read_bytes()
    meta = png_metadata(raw)
    if not meta or not meta.get('width'):
        raise ToolError(f'{what} must be a PNG')
    return meta['width'], meta['height'], sha256(raw)


def tool_edit(args, session):
    """img2img, inpainting under a mask, and reference-guided edits of an existing picture with Klein on the V100."""
    prompt = str(args.get('prompt', '')).strip()
    if not prompt:
        raise ToolError('prompt is empty: say what the picture should be (the whole picture, not only the change)')
    if not args.get('image'):
        raise ToolError('image is required: the picture to edit')
    width, height, image_sha = png_size(str(args['image']), 'image')
    if width % 16 or height % 16:
        raise ToolError(f'the image is {width}x{height}: both sides must be multiples of 16 (pad it, and crop the result)')
    if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
        raise ToolError(f'width and height must be {MIN_SIDE} to {MAX_SIDE}')
    mask = str(args['mask']) if args.get('mask') else None
    mask_sha = None
    if mask:
        mw, mh, mask_sha = png_size(mask, 'mask')
        if (mw, mh) != (width, height):
            raise ToolError(f'the mask is {mw}x{mh}, the image {width}x{height}: they must be the same size')
    denoise = float(args.get('denoise', 0.6 if mask else 0.45))
    if not 0 < denoise <= 1:
        raise ToolError('denoise must be above 0 and at most 1')
    steps, alpha = int(args.get('steps', 16)), float(args.get('alpha', 16.0))
    if not 1 <= steps <= 64:
        raise ToolError('steps must be 1 to 64')
    if alpha <= 1:
        raise ToolError('alpha must be above 1')
    references = [str(v) for v in args.get('references') or []]
    if len(references) > MAX_REFERENCES:
        raise ToolError(f'at most {MAX_REFERENCES} references')
    seed = random.randrange(2**48) if args.get('seed') is None else int(args['seed'])
    intent = str(args.get('intent') or prompt)[:300]
    key = clean_key(args)
    if key:
        wanted = {'prompt': prompt, 'image': image_sha, 'mask': mask_sha, 'denoise': denoise, 'steps': steps, 'alpha': alpha,
                  'references': [sha256(resolve_file(v).read_bytes()) for v in references]}
        existing = claim_key(key, {'tool': 'edit_image', 'wanted': sized(wanted, args), 'seed': seed if args.get('seed') is not None else None})
        if existing:
            receipt, views = run_view(existing['graph'], existing['run'], 1, replayed=True)
            return {**receipt, 'size': [width, height], 'next': next_step(existing['graph'], load_revision(existing['graph'])['nodes'])}, views
    try:
        check_device()
        up_image = {**upload_file(str(args['image'])), 'role': 'image'}
        up_mask = {**upload_file(mask), 'role': 'mask'} if mask else None
        up_refs = [{**upload_file(v), 'role': 'reference'} for v in references]
        nodes = edit_graph(prompt, up_image['input_name'], width, height, steps, alpha, seed, denoise,
                           up_mask['input_name'] if up_mask else None, [u['input_name'] for u in up_refs], reference_size(args))
        inputs = [up_image, *([up_mask] if up_mask else []), *up_refs]
        record = new_graph(args.get('name') or 'edit', intent, nodes, session)
    except Exception:
        if key:
            release_key(key)
        raise
    outcome = launch(lambda submitted: run_graph(record['graph'], None, None, False, session, 1, intent, key=key, claimed=bool(key), inputs=inputs, submitted=submitted,
                                                 timeout_s=args.get('timeout_s'), cancel_on_timeout=bool(args.get('cancel_on_timeout'))), args.get('wait', True))
    receipt, views = outcome
    return {**receipt, 'size': [width, height], 'denoise': denoise, 'masked': bool(mask), 'next': next_step(record['graph'], record['nodes'])}, views


def tool_release_vram(args, _):
    jobs = json.loads(call('/queue'))
    if (jobs.get('queue_running') or jobs.get('queue_pending')) and not args.get('force'):
        raise ToolError('ComfyUI has jobs queued or running: release after they finish (force true unloads anyway; the running job loads them again).')
    return release_vram(str(args.get('why') or 'asked'))


def grid_of(width, height):
    """The grid Core's read draws with grid:true (read-image-marks.ts, gridOf)."""
    short = max(2, min(8, round(8 * min(width, height) / max(width, height))))
    return {'columns': 8, 'rows': short} if width >= height else {'columns': short, 'rows': 8}


def verdict_crop(source, cell):
    """A cell of the same 8-cell grid as Core's read tool, half a cell wider on each side, clipped to the picture."""
    match = re.fullmatch(r'([A-Za-z])(\d{1,2})(?::([A-Za-z])(\d{1,2}))?', str(cell).strip())
    width, height = source.size
    grid = grid_of(width, height)
    columns, rows = grid['columns'], grid['rows']
    if not match:
        raise ToolError(f'cell "{cell}" is not a cell: use "F3" or "E2:F3" of the {columns}x{rows} grid read draws with grid:true')
    across = [ord(match[1].upper()) - 65, ord((match[3] or match[1]).upper()) - 65]
    down = [int(match[2]) - 1, int(match[4] or match[2]) - 1]
    if any(v < 0 or v >= columns for v in across) or any(v < 0 or v >= rows for v in down):
        raise ToolError(f'no cell "{cell}" in the {columns}x{rows} grid of this picture')
    cw, ch = width / columns, height / rows
    return (max(0, math.floor((min(across) - .5) * cw)), max(0, math.floor((min(down) - .5) * ch)),
            min(width, math.ceil((max(across) + 1.5) * cw)), min(height, math.ceil((max(down) + 1.5) * ch)))


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def region_of(source, region, what):
    """A cell, a range of cells, or {x, y, width, height} in source pixels: its record, with the box it means."""
    if isinstance(region, str):
        region = {'cell': region}
    if not isinstance(region, dict):
        raise ToolError(f'{what}: a region is a cell like "E5" or {{x, y, width, height}} in source pixels. Nothing was recorded.')
    label = region.get('label')
    entry = {'label': str(label)[:120]} if label else {}
    if region.get('cell') is not None:
        try:
            box = verdict_crop(source, region['cell'])
        except ToolError as error:
            raise ToolError(f'{what}: {error}. Nothing was recorded.')
        entry = {'cell': str(region['cell']).strip(), **entry}
    else:
        x, y, width, height = (region.get(key) for key in ('x', 'y', 'width', 'height'))
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (x, y, width, height)) or x < 0 or y < 0 or width < 1 or height < 1:
            raise ToolError(f'{what}: a region is a cell like "E5" or {{x, y, width, height}}, whole source pixels. Nothing was recorded.')
        if x + width > source.size[0] or y + height > source.size[1]:
            raise ToolError(f'{what}: ({x},{y},{width},{height}) is outside this {source.size[0]}x{source.size[1]} picture; those are not its pixels. Name it by cell. Nothing was recorded.')
        box = (x, y, x + width, y + height)
    return {**entry, 'source': list(box), 'source_pixels': [box[2] - box[0], box[3] - box[1]], 'small': max(box[2] - box[0], box[3] - box[1]) < SMALL_SOURCE}


def covered(box, boxes):
    """How much of box the union of boxes covers, 0 to 1."""
    clipped = [(max(b[0], box[0]), max(b[1], box[1]), min(b[2], box[2]), min(b[3], box[3])) for b in boxes]
    clipped = [b for b in clipped if b[0] < b[2] and b[1] < b[3]]
    xs = sorted({box[0], box[2], *(v for b in clipped for v in (b[0], b[2]))})
    ys = sorted({box[1], box[3], *(v for b in clipped for v in (b[1], b[3]))})
    area = 0
    for x0, x1 in zip(xs, xs[1:]):
        for y0, y1 in zip(ys, ys[1:]):
            if any(b[0] <= x0 and x1 <= b[2] and b[1] <= y0 and y1 <= b[3] for b in clipped):
                area += (x1 - x0) * (y1 - y0)
    return area / max(1, (box[2] - box[0]) * (box[3] - box[1]))


def review_needed(intent):
    return ('A pass needs defect_review, a search for what is wrong and not only for what was asked: '
            f'regions (cells or {{x,y,width,height}}) covering, read close up, every subject the checks name and the intent names{f" (intent: {intent[:200]})" if intent else ""}; '
            f'categories, each of {", ".join(DEFECT_CATEGORIES)}; and found, the defects, [] if none (a defect can pass only with acceptable true and a reason). '
            'Most reliable: a fresh reviewer given only the picture and intent, asked to list everything wrong; then review "fresh". Nothing was recorded.')


def checked(problems, where, run):
    """run() or its ToolError as one problem; None then."""
    try:
        return run()
    except ToolError as error:
        problems.add(where, str(error).replace(' Nothing was recorded.', ''), 'name a cell of the grid read draws with grid:true, or whole source pixels inside the picture.')
        return None


def defect_review_of(review, source, passed, checks, intent, problems):
    """The review as it is recorded, with each region's box; every problem with it goes into problems.
    categories "all" (or left out) is filled in here with every category, and the record says so."""
    if not isinstance(review, dict):
        problems.add('defect_review', 'must be an object {regions, categories, found}.', review_needed(intent).replace(' Nothing was recorded.', ''))
        return None
    categories, filled = review.get('categories'), False
    if categories is None or categories == 'all':
        categories, filled = list(DEFECT_CATEGORIES), True
    elif not isinstance(categories, list):
        problems.add('defect_review.categories', 'must be a list, or "all".', f'send "all", or the list {list(DEFECT_CATEGORIES)}.')
        categories = []
    else:
        categories = [str(c) for c in categories]
        unknown = [c for c in categories if c not in DEFECT_CATEGORIES]
        if unknown:
            problems.add('defect_review.categories', f'{unknown} are not categories.', f'use only {", ".join(DEFECT_CATEGORIES)}.')
        absent = [c for c in DEFECT_CATEGORIES if c not in categories]
        if absent:
            problems.add('defect_review.categories', f'categories missing {", ".join(absent)}.',
                         'search for each, even where you expect nothing, and list all of them (or send "all").')
    regions = []
    if not isinstance(review.get('regions'), list):
        problems.add('defect_review.regions', 'must be a list of cells or {x,y,width,height}.', 'list the regions you read close up.')
    else:
        if passed and not review['regions']:
            problems.add('defect_review.regions', 'a pass needs regions.', review_needed(intent).replace(' Nothing was recorded.', ''))
        for index, region in enumerate(review['regions']):
            entry = checked(problems, f'defect_review.regions[{index}]', lambda: region_of(source, region, f'region {index + 1}'))
            if entry is not None:
                regions.append(entry)
        unsearched = [check for check in checks if check.get('box') and covered(check['box'], [r['source'] for r in regions]) < REVIEW_COVERS]
        if unsearched:
            problems.add('defect_review.regions', 'Checked areas not searched for defects: '
                         + '; '.join(f'{check["cell"]} ({check["claim"][:60]})' for check in unsearched) + '.',
                         f'add {", ".join(check["cell"] for check in unsearched)} to defect_review regions.')
    found = []
    if not isinstance(review.get('found'), list):
        problems.add('defect_review.found', 'must be a list.', 'list each defect as {defect, cell, acceptable, reason}; [] only if nothing is wrong.')
    else:
        for index, defect in enumerate(review['found']):
            where = f'defect_review.found[{index}]'
            if not isinstance(defect, dict) or not str(defect.get('defect') or '').strip():
                problems.add(where, 'each is {defect, cell, acceptable, reason}.', 'say in defect what is wrong.')
                continue
            if 'acceptable' in defect and not isinstance(defect['acceptable'], bool):
                problems.add(where, 'acceptable must be true or false.', 'send true or false.')
            reason = str(defect.get('reason') or '').strip()
            if passed and defect.get('acceptable') is not True:
                problems.add(where, f'"{str(defect["defect"])[:80]}" blocks a pass.', 'mark it acceptable true with a reason, or record passed false.')
            elif passed and not reason:
                problems.add(where, 'an acceptable defect needs a reason.', 'say why it does not matter here.')
            entry = {'defect': str(defect['defect']).strip(), 'acceptable': defect.get('acceptable') is True, **({'reason': reason} if reason else {})}
            if defect.get('cell') is not None or 'x' in defect:
                place = checked(problems, where, lambda: region_of(source, defect, 'found'))
                if place is not None:
                    entry.update({key: value for key, value in place.items() if key in ('cell', 'source')})
            found.append(entry)
    return {'regions': regions, 'categories': categories, 'found': found, **({'categories_filled': True} if filled else {})}


def crop_view(source, box, scale, form, kind, cell, label, file):
    """One check's crop, and what it is: the same names Core's read gives a view, so one journal holds views from either."""
    from PIL import Image
    crop = source.crop(box)
    width, height = crop.size
    wanted = (max(1, round(width * scale)), max(1, round(height * scale)))
    fit = min(1, CROP_SIDE / max(wanted))
    out = (max(1, round(wanted[0] * fit)), max(1, round(wanted[1] * fit)))
    if out != crop.size:
        crop = crop.resize(out, Image.LANCZOS)
    encoder, mime, _ = CROP_FORMATS[form]
    buffer = io.BytesIO()
    crop.save(buffer, encoder, **({'quality': 92} if encoder == 'JPEG' else {}))
    data = buffer.getvalue()
    file.write_bytes(data)
    upscaled = out[0] > width or out[1] > height
    small = max(width, height) < SMALL_SOURCE
    view = {'kind': kind, 'source': {'x': box[0], 'y': box[1], 'width': width, 'height': height}, 'output': {'width': out[0], 'height': out[1]},
            'scale_x': out[0] / width, 'scale_y': out[1] / height, 'requested_scale': scale, 'byte_budget': None, 'format': form,
            'label': label[:120], 'cell': cell, 'upscaled': upscaled, 'sha256': sha256(data), 'small_source': small, 'file': str(file)}
    notes = [f'upscaled {out[0] / width:g}x: interpolated, it adds no detail.' if upscaled else
             f'shrunk to {round(100 * out[0] / width)}% to fit {CROP_SIDE} px.' if out[0] < width else 'native, not upscaled.']
    if small:
        notes.append(f'This region is small, {width}x{height} source px: a closer look needs a larger generation (generate_image width and height) or an upscale pass, not a bigger crop.')
    text = f'{kind} cell {cell} "{label[:80]}": {width}x{height} source px at ({box[0]},{box[1]}) -> {out[0]}x{out[1]} {form.upper()}, {" ".join(notes)}'
    return view, {'data': data, 'mime': mime, 'text': text}


SELF_REVIEW = ('Recorded as a self-review: the context that wrote the prompt tends to confirm it. Where it counts, give a fresh reviewer only '
               'the picture and intent, ask it to list everything wrong, and record that with review "fresh".')


def verdict_example(args, wanted):
    """The smallest call that passes, built from this call's own checks."""
    checks = [{'claim': c['claim'], 'cell': c['cell']} for c in wanted if c.get('box')] or [{'claim': 'what is right', 'cell': 'E5'}]
    return {'graph': args.get('graph'), 'run': args.get('run'), 'passed': True, 'checks': checks,
            'defect_review': {'regions': [c['cell'] for c in checks], 'categories': 'all', 'found': []}}


def tool_run_verdict(args, session):
    path = run_file(args['graph'], args['run'])
    if not path.exists():
        raise ToolError(f'no run {args["run"]} on graph {args["graph"]}.', code='RUN_NOT_FOUND',
                        retry='Calling again will not help: graph_history lists the runs of a graph.')
    record = json.loads(path.read_text())
    problems = Problems()
    checks = args.get('checks') or []
    if not isinstance(checks, list):
        problems.add('checks', 'must be a list of {claim, cell}.', 'send a list.')
        checks = []
    passed = args.get('passed')
    if not isinstance(passed, bool):
        problems.add('passed', 'must be true or false.', 'send the JSON boolean true or false, not text.')
    if passed is True and not checks:
        problems.add('checks', 'A pass needs checks: for each thing you are passing, {claim, cell}, the cell of the picture that shows it.',
                     'read the picture with grid:true to find the cell.')
    if passed is True and args.get('defects'):
        problems.add('defects', 'A pass cannot carry defects.', 'put each in defect_review found with acceptable true and a reason, or record passed false.')
    review = args.get('review')
    if review is not None and review not in ('self', 'fresh'):
        problems.add('review', 'must be "self" or "fresh".', 'leave it out for self.')
    reviewer = args.get('reviewer')
    if reviewer is not None and not (isinstance(reviewer, dict) and isinstance(reviewer.get('model', ''), str) and isinstance(reviewer.get('given', ''), str)):
        problems.add('reviewer', 'is {model, given}, both text.', 'send both as text.')
    elif review == 'fresh' and not str((reviewer or {}).get('model') or '').strip():
        problems.add('reviewer', 'review "fresh" needs reviewer {model, given}.', 'say which model reviewed in a separate context, and what it was given.')
    if passed is True and args.get('defect_review') is None:
        problems.add('defect_review', 'missing.', review_needed(record.get('intent')).replace(' Nothing was recorded.', ''))
    output = next((entry for entry in record.get('outputs') or [] if entry.get('path') and Path(entry['path']).exists()), None)
    if (checks or args.get('defect_review') is not None) and not output:
        raise ToolError('This run has no picture to check against. Nothing was recorded.', code='RUN_HAS_NO_PICTURE',
                        retry='Calling again will not help: record passed false without checks, or check another run.')
    wanted = []
    for index, check in enumerate(checks):
        where = f'checks[{index}]'
        claim = str(check.get('claim') or '').strip() if isinstance(check, dict) else ''
        if not claim or not check.get('cell'):
            problems.add(where, 'each check needs claim and cell.', 'send {claim, cell}.')
            continue
        scale = check.get('scale', 1)
        if not is_number(scale) or not CROP_SCALES[0] <= scale <= CROP_SCALES[1]:
            problems.add(where, f'scale must be a number from {CROP_SCALES[0]} to {CROP_SCALES[1]}.', 'leave it out for 1.')
            scale = 1
        form = check.get('format', 'png')
        if form not in CROP_FORMATS:
            problems.add(where, 'format must be png or jpeg.', 'leave it out for png.')
            form = 'png'
        wanted.append({'claim': claim, 'cell': str(check['cell']).strip(), 'scale': scale, 'format': form})
    kept, views, image_views, defect_review = [], [], None, None
    source = None
    if output:
        from PIL import Image
        raw = Path(output['path']).read_bytes()
        source = Image.open(io.BytesIO(raw)).convert('RGB')
        for index, check in enumerate(wanted):
            box = checked(problems, f'checks[{index}].cell', lambda: region_of(source, {'cell': check['cell']}, f'check {index + 1}'))
            check['box'] = box['source'] if box else None
        if args.get('defect_review') is not None:
            defect_review = defect_review_of(args['defect_review'], source, passed, wanted, record.get('intent'), problems)
    required = [f'defect_review.categories: all of {", ".join(DEFECT_CATEGORIES)} (or "all", filled in by the server)']
    cells = [check['cell'] for check in wanted if check.get('box')]
    if cells:
        required.append(f'defect_review.regions must cover every checked cell: {", ".join(cells)}')
    problems.raise_if_any('VERDICT_INVALID', required if passed is True else required[:1], verdict_example(args, wanted) if passed is not False else None)
    if output:
        wanted = [check for check in wanted if check.get('box')]
        number = len(record.get('verdicts') or []) + 1
        image_views = {'source_sha256': sha256(raw), 'source_width': source.size[0], 'source_height': source.size[1], 'grid': grid_of(*source.size), 'views': [], 'source_ref': output.get('ref')}
        for index, check in enumerate(wanted):
            file = path.with_name(f'{args["run"]}-v{number}-check{index + 1}.{CROP_FORMATS[check["format"]][2]}')
            view, content = crop_view(source, check['box'], check['scale'], check['format'], f'check {index + 1}', check['cell'], check['claim'], file)
            image_views['views'].append(view)
            views.append(content)
            kept.append({'claim': check['claim'], 'cell': check['cell'], 'source': check['box'], 'crop': str(file), 'output': [view['output']['width'], view['output']['height']], 'upscaled': view['upscaled']})
    if not kept:
        image_views = None
    verdict = {'passed': passed, 'defects': args.get('defects') or [], 'note': args.get('note'), 'checks': kept, 'defect_review': defect_review,
               'review': review or 'self', 'review_stated': review is not None, 'reviewer': reviewer, 'image_views': image_views, 'session': session, 'at': now()}
    record = update_record(path, lambda current: current.setdefault('verdicts', []).append(verdict))
    receipt = {'run': args['run'], 'revision': record.get('revision'), 'verdict': {key: value for key, value in verdict.items() if key not in ('session', 'at', 'image_views')}, 'verdict_state': verdict_state(record)}
    if verdict['review'] == 'self' and (passed or defect_review):
        receipt['review'] = SELF_REVIEW
    if not kept:
        return receipt
    receipt['look'] = 'These are the crops your checks rest on, in order, each said with its source and output pixels. If one does not show its claim, or shows a fault, the pass is not true: record a new verdict.'
    receipt['image_views'] = image_views
    return receipt, views


def tool_graph_history(args, _):
    graph = args['graph']
    revisions = []
    for path in sorted((graph_dir(graph) / 'revisions').glob('*.json')):
        record = json.loads(path.read_text())
        revisions.append({'revision': record['revision'], 'intent': record['intent'], 'changed': record['diff'][:12], 'created': record['created']})
    runs = []
    for path in sorted((graph_dir(graph) / 'runs').glob('*.json')) if (graph_dir(graph) / 'runs').exists() else []:
        record = json.loads(path.read_text())
        with_seed = with_derived_seed(record)
        last = (record.get('verifications') or [{}])[-1]
        runs.append({key: with_seed.get(key) for key in ('run', 'revision', 'status', 'seed', 'seconds', 'error', 'verdicts')} | {'outputs': [{k: e.get(k) for k in ('path', 'width', 'height', 'change_since_previous_run')} for e in record.get('outputs', [])],
                     'verdict_state': verdict_state(record), 'verification_state': last.get('state')})
    return {'graph': graph, 'head': head_of(graph), 'revisions': revisions, 'runs': runs}


def tool_graph_restore(args, session):
    graph = args['graph']
    problems = Problems()
    intent = str(args.get('intent') or '').strip()
    if not intent:
        problems.add('intent', 'missing.', 'say why you are going back.')
    revision = args.get('revision')
    if not isinstance(revision, int) or isinstance(revision, bool) or not revision_path(graph, revision).exists():
        problems.add('revision', f'{revision!r} is not a revision of graph {graph}.', f'one of 1 to {head_of(graph)}; graph_history lists them.')
    problems.raise_if_any('GRAPH_RESTORE_INVALID')
    target = load_revision(graph, revision)
    head = head_of(graph)
    current = load_revision(graph, head)
    diff = diff_nodes(current['nodes'], target['nodes'])
    if not diff:
        return {'graph': graph, 'revision': head, 'note': f'Head already equals revision {args["revision"]}.'}
    saved = save_revision(graph, target['nodes'], intent, [{'op': 'restore', 'revision': int(args['revision'])}], diff, session, head)
    return {'graph': graph, 'revision': saved['revision'], 'restored_from': int(args['revision']), 'changed': diff}


def tool_graph_export(args, _):
    record = load_revision(args['graph'], args.get('revision'))
    path = Path(args['path']).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record['nodes'], ensure_ascii=False, indent=1))
    return {'path': str(path), 'revision': record['revision'], 'note': 'ComfyUI API format. Open it in the ComfyUI interface with Load, or pass it to graph_new as graph.'}


REVISION = {'type': 'integer', 'description': 'Default: the latest.'}
ASYNC = {'wait': {'type': 'boolean', 'description': 'false: return as soon as ComfyUI holds the job; run_status returns it when done, run_cancel stops it. Default true.'},
         'timeout_s': {'type': 'integer', 'description': f'Give up waiting after this long (at most {JOB_TIMEOUT}).'},
         'cancel_on_timeout': {'type': 'boolean', 'description': 'With timeout_s: cancel the job in ComfyUI then, instead of leaving it running.'}}
IDEMPOTENCY_KEY = {'type': 'string', 'description': 'Your name for this one job. Calling again with the same key submits nothing and returns the existing run, whatever became of it, with idempotent_replay true; the same key with another graph revision or seed is refused. To try again after a failure, use a new key.'}
TOOLS = [
    (tool_generate, 'generate_image', 'One image with FLUX 3 Image Klein on the V100, as a new editable graph; the result names the graph to keep working on with graph_edit and graph_run. Describe the picture in full sentences: subject, setting, light, style, any text in quotes. With references the prompt is an edit instruction on those images. Any size up to 4096; bigger is much slower. Queues behind other image jobs.',
     {'prompt': {'type': 'string'}, 'reference_megapixels': {'type': 'number', 'minimum': 0.05, 'maximum': 4, 'description': 'Megapixels each reference is resized to before the model reads it; 1.0 by default. Near the size of the picture being made is much faster.'}, 'references': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_REFERENCES, 'description': 'Refs from earlier receipts or media lists, or file paths, to edit or combine.'}, 'width': {'type': 'integer'}, 'height': {'type': 'integer'},
      'seed': {'type': 'integer', 'description': 'Repeat a result; leave out for a new one.'}, 'steps': {'type': 'integer', 'minimum': 1, 'maximum': 64}, 'alpha': {'type': 'number', 'description': 'Timestep shift, default 16.'}, 'name': {'type': 'string'}, 'intent': {'type': 'string', 'description': 'Why this image is being made.'}, 'idempotency_key': IDEMPOTENCY_KEY, **ASYNC}, ['prompt']),
    (tool_keyframes, 'keyframes', 'Several candidate keyframes from one prompt and its references (e.g. a clay frame from a Geometry Package: the prompt then says how to render it), on the V100: one graph, one run per seed, queued together. Returns every candidate with its seed, receipt, output refs and the device memory peak. wait false returns once ComfyUI holds them.',
     {'prompt': {'type': 'string'}, 'reference_megapixels': {'type': 'number', 'minimum': 0.05, 'maximum': 4, 'description': 'Megapixels each reference is resized to before the model reads it; 1.0 by default. Near the size of the picture being made is much faster.'}, 'references': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_REFERENCES}, 'count': {'type': 'integer', 'minimum': 1, 'maximum': MAX_CANDIDATES},
      'width': {'type': 'integer'}, 'height': {'type': 'integer'}, 'seed': {'type': 'integer', 'description': 'The first candidate\'s seed; the others follow it.'}, 'steps': {'type': 'integer', 'minimum': 1, 'maximum': 64},
      'alpha': {'type': 'number'}, 'name': {'type': 'string'}, 'intent': {'type': 'string'}, 'wait': {'type': 'boolean'}, 'timeout_s': {'type': 'integer'}, 'cancel_on_timeout': {'type': 'boolean'}, 'idempotency_key': IDEMPOTENCY_KEY}, ['prompt']),
    (tool_edit, 'edit_image', 'Change an existing picture with FLUX 3 Image Klein on the V100: img2img (denoise: how much may change, 0.45 by default), and with a mask (a PNG the same size, white = may change) inpainting that keeps everything outside it; references guide the look. The prompt describes the whole picture. Both sides must be multiples of 16. No depth or normal control: the picture itself carries the geometry. Returns the edited image as a run receipt.',
     {'image': {'type': 'string', 'description': 'A ref or a PNG path: the picture to change.'}, 'prompt': {'type': 'string'}, 'mask': {'type': 'string', 'description': 'A PNG the size of the image: white where it may change.'},
      'denoise': {'type': 'number', 'minimum': 0, 'maximum': 1}, 'reference_megapixels': {'type': 'number', 'minimum': 0.05, 'maximum': 4, 'description': 'Megapixels each reference is resized to before the model reads it; 1.0 by default. Near the size of the picture being made is much faster.'}, 'references': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_REFERENCES}, 'seed': {'type': 'integer'},
      'steps': {'type': 'integer', 'minimum': 1, 'maximum': 64}, 'alpha': {'type': 'number'}, 'name': {'type': 'string'}, 'intent': {'type': 'string'}, 'idempotency_key': IDEMPOTENCY_KEY, **ASYNC}, ['image', 'prompt']),
    (tool_capabilities, 'capabilities', 'What this image worker can do now, measured: ComfyUI version and devices, the GPU it must be on (by UUID, with the processes on it), queue, installed models, the operations they allow, limits and policy (paid API nodes refused, VRAM budget, idle release).', {}, []),
    (tool_run_cancel, 'run_cancel', 'Cancel a run that is queued or running: it leaves ComfyUI\'s queue, or is interrupted on the GPU, and its record says cancelled. Nothing else is touched.', {'graph': {'type': 'string'}, 'run': {'type': 'string'}, 'reason': {'type': 'string'}}, ['graph', 'run']),
    (tool_release_vram, 'release_vram', 'Ask ComfyUI to unload its models and free cached GPU memory now (it does so by itself after a failure and when idle). Refused while jobs are queued unless force.', {'why': {'type': 'string'}, 'force': {'type': 'boolean'}}, []),
    (tool_nodes, 'nodes', 'Find ComfyUI nodes. query searches names, categories and descriptions; name gives one node\'s inputs and outputs.', {'query': {'type': 'string'}, 'name': {'type': 'string'}, 'limit': {'type': 'integer'}}, []),
    (tool_models, 'models', 'List the model files installed for ComfyUI, by folder.', {'folder': {'type': 'string'}}, []),
    (tool_upload, 'upload', 'Put an image into ComfyUI\'s input folder. The returned input_name goes in a LoadImage node.', {'path': {'type': 'string', 'description': 'A ref or a path.'}}, ['path']),
    (tool_graph_new, 'graph_new', 'Start a graph: from the Klein arguments (prompt, width, height, steps, alpha, seed, references) or from graph, a ComfyUI API-format node map. Does not run it.',
     {'name': {'type': 'string'}, 'intent': {'type': 'string'}, 'graph': {'type': 'object'}, 'prompt': {'type': 'string'}, 'width': {'type': 'integer'}, 'height': {'type': 'integer'}, 'steps': {'type': 'integer'}, 'alpha': {'type': 'number'}, 'seed': {'type': 'integer'}, 'references': {'type': 'array', 'items': {'type': 'string'}}}, ['intent']),
    (tool_graph_show, 'graph_show', 'Show a graph revision: every node, its class and inputs. A two-item list like ["4", 0] is a link to output 0 of node 4.', {'graph': {'type': 'string'}, 'revision': REVISION, 'full': {'type': 'boolean'}}, ['graph']),
    (tool_graph_edit, 'graph_edit', 'Change a graph, saved as a new revision after checking node classes, input names, link types and choices. Each op is one of: {"op":"set","node":"4","input":"text","value":"..."}; {"op":"set","node":"20","input":"image","file":"/path.png"} uploads the file; {"op":"connect","node":"8","input":"positive","from":"30","output":0}; {"op":"add","node":"31","class_type":"...","inputs":{}}; {"op":"remove","node":"31"}; {"op":"unset","node":"31","input":"x"}; {"op":"import","from_graph":"id","prefix":"b"} copies another graph in, with its node ids prefixed, to compose them. Returns exactly what changed.',
     {'graph': {'type': 'string'}, 'expected_revision': {'type': 'integer', 'description': 'The revision you looked at. A newer head refuses the edit.'}, 'intent': {'type': 'string', 'description': 'Why: the defect or goal this addresses.'}, 'ops': {'type': 'array', 'items': {'type': 'object'}}}, ['graph', 'expected_revision', 'intent', 'ops']),
    (tool_graph_run, 'graph_run', 'Run a graph revision and return its images, full-size paths and a receipt, with how much each output changed since the previous run. The view is at most 2000 px; to check detail, read the ref with regions. The same seed and revision give the same picture. seed sets every sampler; new_seed picks a new one.',
     {'graph': {'type': 'string'}, 'revision': REVISION, 'seed': {'type': 'integer'}, 'new_seed': {'type': 'boolean'}, 'previews': {'type': 'integer', 'description': 'How many outputs to view, default 2.'}, 'intent': {'type': 'string'}, 'idempotency_key': IDEMPOTENCY_KEY, **ASYNC}, ['graph']),
    (tool_run_status, 'run_status', 'Look up a run by id. A very large image can outlast its call, and a server can die during one: this settles the run against ComfyUI and returns it once it is ready, without running it again. status unknown means ComfyUI cannot say what became of it.', {'graph': {'type': 'string'}, 'run': {'type': 'string'}, 'previews': {'type': 'integer'}}, ['graph', 'run']),
    (tool_run_verdict, 'run_verdict', 'Record what you found looking at a run, into the graph history. Only verdict_state passed is a pass. '
     'A pass needs checks, one per claim with the grid cell that shows it, and defect_review: a picture can hold all it was asked for and still be wrong, like a halved egg with no cut face. '
     'Read close up regions covering every subject of the intent and checks, search each category, and list what is wrong in found, [] only if nothing is; a found defect passes only if acceptable with a reason. '
     'Most reliable: a fresh reviewer given only the picture and intent, asked to "list everything wrong", recorded as review fresh; the model that wrote the prompt tends to confirm it. '
     'Crops come back at source pixels as PNG; scale enlarges but adds no detail: for a small region generate larger (width, height) or upscale. '
     'Rules for a pass, all checked in one go (a refusal lists every one that fails, with the fix): passed is a boolean; checks has at least one {claim, cell}; '
     'defect_review has regions (cells or {x,y,width,height}) that cover every checked cell, categories = every category (send "all" and the server fills them in), '
     'and found ([] if nothing is wrong; a found defect needs acceptable true and a reason). '
     'Example: {"passed":true,"checks":[{"claim":"her hand holds the pen","cell":"E5"}],"defect_review":{"regions":["E5"],"categories":"all","found":[]}}.',
     {'graph': {'type': 'string'}, 'run': {'type': 'string'}, 'passed': {'type': 'boolean'}, 'defects': {'type': 'array', 'items': {'type': 'string'}, 'description': 'On a failure.'}, 'note': {'type': 'string'},
      'checks': {'type': 'array', 'items': {'type': 'object', 'properties': {'claim': {'type': 'string', 'description': 'What you say is right, e.g. her hand holds the pen'}, 'cell': {'type': 'string', 'description': 'F3 or E2:F3, from read with image grid:true'},
                                                                          'scale': {'type': 'number', 'minimum': CROP_SCALES[0], 'maximum': CROP_SCALES[1], 'description': 'Default 1'}, 'format': {'type': 'string', 'enum': list(CROP_FORMATS), 'description': 'Default png'}}, 'required': ['claim', 'cell']}},
      'defect_review': {'type': 'object', 'properties': {'regions': {'type': 'array', 'items': {'type': ['string', 'object']}, 'description': 'Cells, or {x,y,width,height} source pixels, with optional label'},
                                                         'categories': {'type': ['array', 'string'], 'items': {'type': 'string', 'enum': list(DEFECT_CATEGORIES)},
                                                                        'description': 'Every category, each searched: ' + ', '.join(DEFECT_CATEGORIES) + '; or "all", filled in by the server'},
                                                         'found': {'type': 'array', 'items': {'type': 'object', 'properties': {'defect': {'type': 'string'}, 'cell': {'type': 'string'}, 'acceptable': {'type': 'boolean'}, 'reason': {'type': 'string'}}, 'required': ['defect']}}},
                        'required': ['regions', 'found']},
      'review': {'type': 'string', 'enum': ['self', 'fresh'], 'description': 'Who did defect_review. Default self'},
      'reviewer': {'type': 'object', 'properties': {'model': {'type': 'string'}, 'given': {'type': 'string', 'description': 'What it saw'}}, 'description': 'For fresh: the separate reviewer'}}, ['graph', 'run', 'passed']),
    (tool_run_verify, 'run_verify', 'Measure a run against its output files: parse the prompt and workflow embedded in each output PNG and compare seed, sampler, scheduler, steps, cfg, the prompt text and the whole graph with the receipt. Written into the run as verifications, tool-measured, apart from verdicts. It shows what ComfyUI says it ran, not what the picture looks like. Runs by itself when a run completes.', {'graph': {'type': 'string'}, 'run': {'type': 'string'}}, ['graph', 'run']),
    (tool_graph_history, 'graph_history', 'Every revision of a graph with why and what changed, and every run with its result and verdicts.', {'graph': {'type': 'string'}}, ['graph']),
    (tool_graph_restore, 'graph_restore', 'Go back: makes a new revision equal to an earlier one. Nothing is lost.', {'graph': {'type': 'string'}, 'revision': {'type': 'integer'}, 'intent': {'type': 'string'}}, ['graph', 'revision', 'intent']),
    (tool_graph_export, 'graph_export', 'Write a graph revision to a file as an editable ComfyUI API-format workflow.', {'graph': {'type': 'string'}, 'revision': REVISION, 'path': {'type': 'string'}}, ['graph', 'path']),
]
HANDLERS = {name: handler for handler, name, _, _, _ in TOOLS}


def invoke(name, args, session):
    if name not in HANDLERS:
        raise ToolError(f'unknown tool {name}')
    return HANDLERS[name](args, session)


def shown(receipt):
    """A receipt as the model reads it: refs to use, with the full hashes left in the run file."""
    body = {key: value for key, value in receipt.items() if key not in ('workflow_sha256', 'comfy_prompt_id', 'client_prompt_id', 'owner', 'tool_version', 'verifications', 'session', 'started', 'finished', 'backend', 'cached_nodes')}
    if len(body.get('seeds') or {}) <= 1:
        body.pop('seeds', None)
    if body.get('models'):
        body['models'] = [{key: entry[key] for key in ('name', 'state', 'size', 'reason') if key in entry} for entry in body['models']]
    if receipt.get('verifications'):
        last = receipt['verifications'][-1]
        body['verification'] = {'state': last.get('state'), 'kind': last.get('kind'), 'mismatches': [m for entry in last.get('outputs', []) for m in entry.get('mismatches', [])][:12]}
    if 'outputs' in body:
        body['outputs'] = [{key: value for key, value in entry.items() if key != 'sha256'} for entry in body['outputs']]
        body['how_to_use'] = 'Name an image by its ref. A ref works as a path in every tool, in references here, and in shell commands.'
    return body


def answer_size(body):
    return len(json.dumps(body, ensure_ascii=False).encode('utf8', 'surrogatepass'))


def trimmed(value, path, keep, clip, omitted):
    """The same shape with less in it: every field stays, a list or node map holds fewer items, a text is shorter. What went is noted."""
    field = path.rsplit('.', 1)[-1]
    if isinstance(value, str):
        if len(value) <= clip or field in ANSWER_WHOLE_TEXT:
            return value
        omitted['text_clipped'] = omitted.get('text_clipped', 0) + 1
        return value[:clip] + '...'

    def note(total, kept):
        known = omitted.get(path) or {'kept': kept, 'total': 0}
        omitted[path] = {'kept': kept, 'total': max(known['total'], total)}
    if isinstance(value, list):
        items = value
        if field in ANSWER_NEWEST_LAST:
            # Latest last, and Core reads the last: that one stays whatever else goes.
            items = value[-max(keep, 1):]
        elif len(value) > keep:
            # What failed is what a reader of a cut list most needs.
            items = sorted(value, key=lambda item: not (isinstance(item, dict) and item.get('state') == 'mismatch'))[:keep]
        if len(items) < len(value):
            note(len(value), len(items))
        if field == 'verifications':
            return [trimmed(item, f'{path}[]', keep if item is items[-1] else 0, clip, omitted) for item in items]
        return [trimmed(item, f'{path}[]', keep, clip, omitted) for item in items]
    if isinstance(value, dict):
        items = list(value.items())
        if field in ANSWER_NODE_MAPS and len(items) > keep:
            note(len(items), keep)
            items = items[:keep]
        return {key: trimmed(item, f'{path}[]' if field in ANSWER_NODE_MAPS else f'{path}.{key}', keep, clip, omitted) for key, item in items}
    return value


def fit_answer(body):
    """An answer Core can read. Nothing changes under the limit; over it, the full story stays in the run file, and answer_truncated says so."""
    if not isinstance(body, dict) or not isinstance(body.get('run'), str) or answer_size(body) <= ANSWER_LIMIT:
        return body
    for keep, clip in ANSWER_TRIMS:
        omitted = {}
        cut = {key: trimmed(value, key, keep, clip, omitted) for key, value in body.items()}
        cut['answer_truncated'] = {'why': 'This answer is cut to stay readable by OpenCode; state and run are exact.', 'omitted': omitted}
        if body.get('graph'):
            cut['answer_truncated']['full_in'] = str(Path(a.home) / 'graphs' / body['graph'] / 'runs' / f'{body["run"]}.json')
        if answer_size(cut) <= ANSWER_LIMIT:
            return cut
    return cut


def result_content(outcome):
    if isinstance(outcome, tuple):
        receipt, views = outcome
        content = [{'type': 'text', 'text': json.dumps(fit_answer(shown(receipt)), ensure_ascii=False)}]
        for view in views:
            # A preview is JPEG bytes; a verdict crop says its own type, with a caption before it as Core's read gives one.
            if isinstance(view, dict):
                content += [{'type': 'text', 'text': view['text']}, {'type': 'image', 'data': base64.b64encode(view['data']).decode(), 'mimeType': view['mime']}]
            else:
                content.append({'type': 'image', 'data': base64.b64encode(view).decode(), 'mimeType': 'image/jpeg'})
        return content
    return [{'type': 'text', 'text': json.dumps(fit_answer(outcome), ensure_ascii=False)}]


def change_receipt(name, args, outcome, session):
    """The same answer every recoverable change gives (Core checkpoints, Blender, this tool): why, which entity, what
    changed, and the handle to come back to. OpenCode forwards a tool's _meta to Trace."""
    if name not in ('generate_image', 'graph_new', 'graph_edit', 'graph_restore', 'graph_run', 'keyframes') or not isinstance(outcome, dict):
        return None
    graph, revision = outcome.get('graph'), outcome.get('revision')
    if not graph or revision is None:
        return None
    return {'handle': f'comfy:{graph}@{revision}', 'why': {'intent': args.get('intent') or outcome.get('intent'), 'source': 'comfy', 'session': session},
            'entities': sorted({line.split()[2] for line in outcome.get('changed') or [] if len(line.split()) > 2}) or None, 'changed': (outcome.get('changed') or [])[:24] or None,
            'outputs': [entry.get('ref') for entry in outcome.get('outputs') or [] + [o for c in outcome.get('candidates') or [] for o in c.get('outputs') or []]] or None, 'back': {'tool': 'graph_restore', 'graph': graph, 'revision': outcome.get('parent') or revision}}


def respond(message_id, result=None, error=None):
    body = {'jsonrpc': '2.0', 'id': message_id, **({'error': error} if error else {'result': result})}
    with write_lock:
        sys.stdout.write(json.dumps(body) + '\n')
        sys.stdout.flush()


CORE_KEY = 'ai.opencode/idempotencyKey'
CORE_KEY_TOOLS = ('generate_image', 'graph_run', 'keyframes', 'edit_image')


def handle_call(message_id, params, event):
    cancel_of_thread.event = event
    cancel_of_thread.progress_token = (params.get('_meta') or {}).get('progressToken')
    session = (params.get('_meta') or {}).get('ai.opencode/sessionID')
    name, args = params.get('name'), params.get('arguments') or {}
    if name in CORE_KEY_TOOLS and args.get('idempotency_key') is None and (params.get('_meta') or {}).get(CORE_KEY) is not None:
        # As if the caller had passed it, so it meets every rule a key meets. An explicit one wins.
        args = {**args, 'idempotency_key': params['_meta'][CORE_KEY]}
    try:
        outcome = invoke(name, args, session)
        body = outcome[0] if isinstance(outcome, tuple) else outcome
        # What a crop is goes to metadata, as Core's read puts it, and stays out of the text the model reads.
        image_views = body.pop('image_views', None) if isinstance(body, dict) else None
        result = {'content': result_content(outcome)}
        receipt = change_receipt(name, args, body, session)
        if receipt or image_views:
            result['_meta'] = {**(receipt or {}), **({'image_views': image_views} if image_views else {})}
        respond(message_id, result)
    except Exception as error:
        respond(message_id, {'isError': True, 'content': [{'type': 'text', 'text': error_text(error)}]})
    finally:
        cancels.pop(message_id, None)


def serve():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method, message_id = message.get('method'), message.get('id')
        if method == 'notifications/cancelled':
            event = cancels.get((message.get('params') or {}).get('requestId'))
            if event:
                event.set()
            continue
        if message_id is None:
            continue
        if method == 'initialize':
            respond(message_id, {'protocolVersion': message.get('params', {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'comfy', 'version': VERSION}})
        elif method == 'tools/list':
            respond(message_id, {'tools': [{'name': name, 'description': about, 'inputSchema': {'type': 'object', 'properties': properties, 'required': required}} for _, name, about, properties, required in TOOLS]})
        elif method == 'ping':
            respond(message_id, {})
        elif method == 'tools/call':
            # Each call on its own thread: a long render must not hold up a graph read, and ComfyUI keeps its own queue.
            event = threading.Event()
            cancels[message_id] = event
            threading.Thread(target=handle_call, args=(message_id, message.get('params') or {}, event), daemon=True).start()
        else:
            respond(message_id, error={'code': -32601, 'message': 'method not found'})


def remote_options_problem(options):
    if not options.model_host and not options.model_remote_root:
        return None
    if not options.model_host or not options.model_remote_root:
        return '--model-host and --model-remote-root go together'
    if options.model_root:
        return '--model-root reads models here and --model-host reads them there: choose one'
    if not REMOTE_HOST.match(options.model_host):
        return f'--model-host {options.model_host}: not a plain host name'
    for root in options.model_remote_root:
        place = PurePosixPath(root)
        if not place.is_absolute() or '..' in place.parts or len(place.parts) < 2 or str(place) != root.rstrip('/') or any(ord(char) < 32 for char in root):
            return f'--model-remote-root {root}: must be an absolute, plain directory other than /'
    return None


def main():
    global a
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', default='http://127.0.0.1:18188')
    parser.add_argument('--home', default=str(Path.home() / '.local/share/opencode-comfy'))
    parser.add_argument('--archive', default=str(Path.home() / '.local/share/opencode/media-archive'))
    parser.add_argument('--width', type=int, default=1248)
    parser.add_argument('--height', type=int, default=1248)
    parser.add_argument('--model-root', action='append', default=[], help='A ComfyUI models folder this process can read, to hash the models a graph names. Repeatable. Never assumed: ComfyUI may be on another machine, and a same-named local file is not its model.')
    parser.add_argument('--model-host', help='The host holding the model files, as ssh names it, when ComfyUI is reached through a tunnel. Hashing asks it in the background, by fixed read-only commands.')
    parser.add_argument('--model-remote-root', action='append', default=[], help='An absolute real directory on --model-host that models may be read from. Repeatable: the models folder, and any folder its links lead to. A name or link leading anywhere else is refused.')
    parser.add_argument('--device-uuid', help='The GPU ComfyUI must be on, by its UUID (nvidia-smi -L). Jobs are refused when ComfyUI is not on it, and each run records its memory.')
    parser.add_argument('--device-host', help='The host that GPU is in, as ssh names it; default this one.')
    parser.add_argument('--vram-budget-mib', type=int, default=14336, help='What this worker may need of the GPU; a job is refused while other processes leave less.')
    parser.add_argument('--idle-release-s', type=int, default=900, help='Unload ComfyUI\'s models this long after the last run settles, if nothing is queued; 0 never.')
    parser.add_argument('--call', nargs=2, metavar=('TOOL', 'JSON'))
    a = parser.parse_args()
    problem = remote_options_problem(a)
    if problem:
        parser.error(problem)
    if a.device_uuid and not GPU_UUID.match(a.device_uuid):
        parser.error(f'--device-uuid {a.device_uuid}: not a GPU UUID (GPU-xxxxxxxx-xxxx-…)')
    if a.device_host and not REMOTE_HOST.match(a.device_host):
        parser.error(f'--device-host {a.device_host}: not a plain host name')
    Path(a.home).mkdir(parents=True, exist_ok=True)
    (Path(a.home) / 'graphs').mkdir(exist_ok=True)
    if a.call:
        outcome = invoke(a.call[0], json.loads(a.call[1]), None)
        print(json.dumps(outcome[0] if isinstance(outcome, tuple) else outcome, ensure_ascii=False))
    else:
        # Not on one-shot --call: that process would exit in the middle of it, and run_status settles its own run anyway.
        threading.Thread(target=sweep, daemon=True).start()
        serve()


if __name__ == '__main__':
    main()
