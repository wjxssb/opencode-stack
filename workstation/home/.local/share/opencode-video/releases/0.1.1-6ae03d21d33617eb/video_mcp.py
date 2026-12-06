#!/usr/bin/env python3
"""Video worker: one job interface for any video backend, as OpenCode tools. Standard-library MCP over stdio.

  video_mcp.py --backends FILE --devices FILE --home DIR                        serve MCP
  video_mcp.py ... --call TOOL '{"json": "args"}'                                one call, prints the result
Tools: capabilities, plan, submit, status, cancel, jobs. OpenCode shows them under the server's configured name
(videogen_status, …); --tool-prefix tells this tool that name, so its own hints name the tools the agent has.

2026-11-09, the user: "当前不允许为了运行视频模型占用两张 LLM GPU。请实现统一的 VideoRenderer / VideoWorker 抽象 … 能力必须来自
真实工作流、模型接口或运行时验证 … 没有 API Key、余额或相应算力时：实现完整适配接口、契约测试与本地 Fixture 验证。明确记录未完成
真实推理验收。不得提交付费任务或自动购买服务。"

Backends come from the registry (--backends), each one kind of adapter:
  remote   a service speaking opencode-video/1 (below): a vendor gateway, a render server, a future local GPU worker
           (device_uuid: refused when that GPU is one the DeviceRegistry reserves for the LLM), or the CPU fixture
  comfyui  a ComfyUI: what it can do is read from its node schemas and installed models, per workflow template
Capabilities: text_to_video, image_to_video, video_to_video, depth_control, normal_control, pose_control, mask_control,
camera_control, multi_keyframe. None is assumed: a remote service states its own (GET /v1/capabilities, measured when
asked), a ComfyUI workflow counts only when every node it uses and every model it loads is installed.

A job is planned (which Geometry Package channels feed which inputs, at the backend's size and rate; what is missing),
its inputs made by the Control Adapter (the package is never changed), then submitted. Its record exists before the
backend hears of it; an answer lost in transit leaves it RECOVERABLE and it is found again by its client_job_id, never
submitted twice. Paid backends are refused unless the registry, which the user edits, allows them. Results are kept by
content hash with every input's hash, the package's manifest hash and the backend's own receipt.

opencode-video/1, JSON over HTTP, Authorization: Bearer <key> when the backend has one:
  GET  /v1/capabilities                  {"protocol", "service", "models": [{"id", "capabilities", "limits", "inputs"}],
                                          "billing": "free"|"paid"|"fixture", "fixture": bool}
  POST /v1/inputs                        raw bytes, X-Content-SHA256 → {"input_id", "sha256", "bytes"}
  POST /v1/jobs                          {"client_job_id", "model", "mode", "prompt", "negative_prompt", "inputs",
                                          "params"} → {"job_id", "status"}
  GET  /v1/jobs/<id> | /v1/jobs?client_job_id=X   {"job_id", "status": queued|running|succeeded|failed|cancelled,
                                          "progress", "outputs": [{"output_id", "sha256", "bytes", "mime"}], "error",
                                          "receipt"}
  POST /v1/jobs/<id>/cancel              {"status"}
  GET  /v1/outputs/<output_id>           the bytes
"""
import argparse, contextlib, fcntl, hashlib, http.client, json, os, re, shutil, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

VERSION = '0.1.1'
PREFIX = 'video'   # the MCP server's name in OpenCode's configuration (--tool-prefix): what the agent's tools are called
PROTOCOL = 'opencode-video/1'
CAPABILITIES = ('text_to_video', 'image_to_video', 'video_to_video', 'depth_control', 'normal_control', 'pose_control',
                'mask_control', 'camera_control', 'multi_keyframe')
# Which Geometry Package channel feeds which control, through the Control Adapter.
CONTROL_CHANNELS = {'depth_control': 'depth', 'normal_control': 'normal', 'pose_control': 'pose', 'mask_control': 'mask'}
STATES = ('CREATED', 'QUEUED', 'RUNNING', 'VERIFYING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'RECOVERABLE')
UNFINISHED = ('CREATED', 'QUEUED', 'RUNNING', 'VERIFYING', 'RECOVERABLE')
REMOTE_STATE = {'queued': 'QUEUED', 'running': 'RUNNING', 'succeeded': 'VERIFYING', 'failed': 'FAILED', 'cancelled': 'CANCELLED'}
NAME = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
POLL_EVERY = 2
JOB_TIMEOUT = 3600

# ComfyUI video workflows this worker knows how to build, and what each needs installed. A template counts only when all
# of it is there; until a run on the real backend passes, its graph is marked unverified.
COMFY_TEMPLATES = {
    'ltxv-image-to-video': {
        'capabilities': ['image_to_video', 'text_to_video'],
        'nodes': ['CheckpointLoaderSimple', 'CLIPLoader', 'LTXVImgToVideo', 'LTXVConditioning', 'LTXVScheduler', 'SamplerCustom', 'KSamplerSelect', 'VAEDecode', 'CreateVideo', 'SaveVideo', 'LoadImage', 'CLIPTextEncode'],
        'models': {'checkpoints': r'ltx', 'text_encoders': r't5'},
        'verified': False,
    },
    'wan-vace-control': {
        'capabilities': ['image_to_video', 'depth_control', 'pose_control', 'mask_control', 'multi_keyframe', 'video_to_video'],
        'nodes': ['UNETLoader', 'CLIPLoader', 'VAELoader', 'WanVaceToVideo', 'TrimVideoLatent', 'KSampler', 'VAEDecode', 'CreateVideo', 'SaveVideo', 'LoadImage', 'LoadVideo', 'CLIPTextEncode'],
        'models': {'diffusion_models': r'wan.*vace|vace.*wan', 'text_encoders': r'umt5', 'vae': r'wan'},
        'verified': False,
    },
}

a = None
write_lock = threading.Lock()


class ToolError(Exception):
    pass


# ---- records ------------------------------------------------------------------------------------------------------------
def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def sha256_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


@contextlib.contextmanager
def store_lock():
    """One writer at a time over the job records and keys: every OpenCode client runs its own copy of this server."""
    with (Path(a.home) / '.store.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def write_durable(path, value):
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:6]}')
    with open(tmp, 'w') as f:
        json.dump(value, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def job_path(job):
    if not NAME.match(str(job)):
        raise ToolError(f'bad job id: {job}')
    return Path(a.home) / 'jobs' / f'{job}.json'


def load_job(job):
    path = job_path(job)
    if not path.exists():
        raise ToolError(f'no job {job}')
    return json.loads(path.read_text())


def update_job(job, change):
    with store_lock():
        path = job_path(job)
        record = json.loads(path.read_text())
        change(record)
        record['updated'] = now()
        write_durable(path, record)
    return record


def set_state(record, state, **extra):
    record['history'] = [*(record.get('history') or []), {'at': now(), 'state': state, **({'note': extra.pop('note')} if 'note' in extra else {})}]
    record['state'] = state
    record.update(extra)


# ---- registry and devices -----------------------------------------------------------------------------------------------
def registry():
    data = json.loads(Path(a.backends).read_text()) if a.backends and Path(a.backends).exists() else {'backends': []}
    return {b['id']: b for b in data.get('backends', [])}


def reserved_gpus():
    """The GPUs the DeviceRegistry keeps for the LLM: no video backend may run on one."""
    if not a.devices or not Path(a.devices).exists():
        return {}
    data = json.loads(Path(a.devices).read_text())
    return {d['uuid']: d for d in data.get('devices', []) if d.get('reserved')}


def named(tool):
    return f'{PREFIX}_{tool}'


def backend(name):
    found = registry().get(name)
    if not found:
        raise ToolError(f'no backend {name}; {named("capabilities")} lists them')
    return found


def device_refusal(b):
    uuid_ = b.get('device_uuid')
    if uuid_ and uuid_ in reserved_gpus():
        held = reserved_gpus()[uuid_]
        return f'RESERVED_GPU: backend {b["id"]} runs on {uuid_} ({held.get("name")} on {held.get("host")}), which the DeviceRegistry reserves for {held.get("role", "the LLM")}'
    return None


# ---- remote adapter (opencode-video/1) ----------------------------------------------------------------------------------
def remote_call(b, path, body=None, raw=None, method=None, timeout=30, headers=None):
    if not b.get('url'):
        raise ToolError(f'backend {b["id"]} has no url')
    key = os.environ.get(b['auth_env']) if b.get('auth_env') else None
    head = {'content-type': 'application/json', **(headers or {})}
    if key:
        head['authorization'] = f'Bearer {key}'
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(b['url'].rstrip('/') + path, data=data, headers=head, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
        return payload if raw is not None and path.startswith('/v1/outputs') else (json.loads(payload) if payload else {})


def remote_capabilities(b):
    if b.get('auth_env') and not os.environ.get(b['auth_env']):
        return {'available': False, 'reason': f'no API key: {b["auth_env"]} is not set here', 'models': []}
    refusal = device_refusal(b)
    if refusal:
        return {'available': False, 'reason': refusal, 'models': []}
    try:
        stated = remote_call(b, '/v1/capabilities', timeout=10)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return {'available': False, 'reason': f'not reachable at {b.get("url")}: {error}'[:300], 'models': []}
    if stated.get('protocol') != PROTOCOL:
        return {'available': False, 'reason': f'speaks {stated.get("protocol")!r}, not {PROTOCOL}', 'models': []}
    models = [{**m, 'capabilities': [c for c in m.get('capabilities', []) if c in CAPABILITIES], 'source': 'stated by the service (GET /v1/capabilities)'}
              for m in stated.get('models', [])]
    # the stricter of what the service says and what the registry says: either one calling it paid makes it paid
    billing = 'paid' if 'paid' in (stated.get('billing'), b.get('billing')) else stated.get('billing') or b.get('billing') or 'unknown'
    return {'available': bool(models), 'reason': None if models else 'the service lists no model', 'models': models, 'billing': billing,
            'fixture': bool(stated.get('fixture')), 'service': stated.get('service')}


# ---- comfyui adapter: what the node schemas and installed models allow -------------------------------------------------
def comfy_get(b, path, timeout=60):
    with urllib.request.urlopen(b['url'].rstrip('/') + path, timeout=timeout) as response:
        return json.loads(response.read())


def comfy_capabilities(b):
    refusal = device_refusal(b)
    if refusal:
        return {'available': False, 'reason': refusal, 'models': []}
    try:
        info = comfy_get(b, '/object_info', timeout=120)
        folders = {}
        for folder in ('checkpoints', 'diffusion_models', 'text_encoders', 'vae', 'loras'):
            try:
                folders[folder] = comfy_get(b, f'/models/{folder}')
            except (urllib.error.URLError, OSError, ValueError):
                folders[folder] = []
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return {'available': False, 'reason': f'ComfyUI not reachable at {b.get("url")}: {error}'[:300], 'models': []}
    templates = []
    for name, t in COMFY_TEMPLATES.items():
        nodes_missing = [n for n in t['nodes'] if n not in info]
        models_missing = {folder: pattern for folder, pattern in t['models'].items()
                          if not any(re.search(pattern, f, re.I) for f in folders.get(folder, []))}
        templates.append({'id': name, 'capabilities': t['capabilities'] if not nodes_missing and not models_missing else [],
                          'would_provide': t['capabilities'], 'nodes_missing': nodes_missing, 'models_missing': models_missing,
                          'graph_verified_by_a_run': t['verified'],
                          'source': 'measured: /object_info node schemas and /models folders of this ComfyUI'})
    usable = [t for t in templates if t['capabilities']]
    return {'available': bool(usable), 'reason': None if usable else 'no video workflow has all its nodes and models installed',
            'models': usable, 'templates': templates, 'installed': {k: v for k, v in folders.items() if v}, 'billing': 'free'}


def capabilities_of(b):
    kind = b.get('kind')
    if kind == 'remote':
        caps = remote_capabilities(b)
    elif kind == 'comfyui':
        caps = comfy_capabilities(b)
    else:
        caps = {'available': False, 'reason': f'unknown backend kind {kind!r}', 'models': []}
    return {'backend': b['id'], 'kind': kind, 'url': b.get('url'), 'device_uuid': b.get('device_uuid'), **caps}


def tool_capabilities(args, _):
    names = [args['backend']] if args.get('backend') else list(registry())
    found = [capabilities_of(backend(n)) for n in names]
    return {'backends': found, 'real_inference_available': any(c['available'] and not c.get('fixture') for c in found),
            'note': 'A capability is listed only when the backend states it or its workflow has every node and model installed.'}


# ---- planning: the package's channels into one model's inputs ------------------------------------------------------------
def pick_model(caps, wanted, model_id=None):
    models = caps.get('models') or []
    if model_id:
        models = [m for m in models if m.get('id') == model_id]
    best = max(models, key=lambda m: len(set(wanted) & set(m.get('capabilities', []))), default=None)
    return best


def plan(args):
    b = backend(args['backend'])
    caps = capabilities_of(b)
    if not caps['available']:
        raise ToolError(f'BACKEND_UNAVAILABLE: {b["id"]}: {caps["reason"]}')
    package = Path(args['package']).resolve() if args.get('package') else None
    keyframes = [str(Path(k).resolve()) for k in args.get('keyframes') or []]
    mode = args.get('mode') or ('image_to_video' if keyframes else 'text_to_video')
    controls = list(args.get('controls') or [])
    wanted = [mode, *controls] + (['multi_keyframe'] if len(keyframes) > 1 else [])
    model = pick_model(caps, wanted, args.get('model'))
    if model is None:
        raise ToolError(f'BACKEND_UNAVAILABLE: {b["id"]} lists no model')
    have = set(model.get('capabilities', []))
    missing = [c for c in wanted if c not in have]
    if mode in missing or (missing and not args.get('allow_missing')):
        raise ToolError(f'MISSING_CAPABILITY: {b["id"]}/{model.get("id")} lacks {missing} (it has {sorted(have)}). '
                        'Choose another backend, or allow_missing true to drop the controls it lacks.')
    controls = [c for c in controls if c in have]
    limits = model.get('limits') or {}
    if (controls or 'camera_control' in wanted) and package is None:
        raise ToolError('controls need package: a Geometry Package directory')
    manifest = json.loads((package / 'manifest.json').read_text()) if package else None
    if package:
        report = package / 'validation' / 'report.json'
        if not report.exists() or not json.loads(report.read_text()).get('pass'):
            raise ToolError(f'NOT_VALIDATED: {package} has no passing validation; validate it first')
    fps = float(args.get('fps') or limits.get('fps') or (manifest['frames']['fps'] if manifest else 24))
    size = args.get('resolution') or limits.get('resolution') or (manifest['resolution'] if manifest else [1280, 720])
    frames = args.get('frames') or ([manifest['frames']['start'], manifest['frames']['end']] if manifest else None)
    adapter_spec = None
    channels = [CONTROL_CHANNELS[c] for c in controls if c in CONTROL_CHANNELS]
    if channels:
        adapter_spec = {'resolution': size, 'fps': fps, 'frames': frames, 'channels': channels, 'video': True,
                        'depth': (model.get('inputs') or {}).get('depth') or {'encoding': 'inverse', 'range': 'clip', 'bits': 16},
                        'normal': (model.get('inputs') or {}).get('normal') or {'space': 'camera_opencv'}}
        if 'mask' in channels:
            adapter_spec['mask'] = {'instances': args.get('mask_instances') or []}
            if not adapter_spec['mask']['instances']:
                raise ToolError('mask_control needs mask_instances: which scene_graph instances to mask')
    max_frames = limits.get('max_frames')
    count = None
    if frames:
        count = int((frames[1] - frames[0]) / (manifest['frames']['fps'] if manifest else fps) * fps) + 1
        if max_frames and count > max_frames:
            raise ToolError(f'TOO_LONG: {count} frames at {fps:g} fps; {b["id"]}/{model["id"]} takes at most {max_frames}')
    return {'backend': b['id'], 'kind': b['kind'], 'billing': caps.get('billing'), 'fixture': bool(caps.get('fixture')),
            'model': model.get('id'), 'mode': mode, 'controls': controls, 'dropped': missing, 'camera': 'camera_control' in controls,
            'keyframes': keyframes, 'package': str(package) if package else None,
            'package_manifest_sha256': sha256_file(package / 'manifest.json') if package else None,
            'fps': fps, 'resolution': size, 'frames': frames, 'frame_count': count, 'adapter': adapter_spec,
            'prompt': str(args.get('prompt') or ''), 'negative_prompt': str(args.get('negative_prompt') or ''),
            'params': args.get('params') or {}}


def tool_plan(args, _):
    return plan(args)


# ---- submission -------------------------------------------------------------------------------------------------------
def clean_key(args):
    key = args.get('idempotency_key')
    if key is None:
        return None
    if not isinstance(key, str) or not key.strip() or len(key) > 256:
        raise ToolError('idempotency_key must be a non-empty string of at most 256 characters')
    return key


def key_path(key):
    return Path(a.home) / 'keys' / f'{sha256_bytes(key.encode())}.json'


def make_inputs(record):
    """The Control Adapter's output for this plan, in the job's own folder (never inside the package)."""
    p = record['plan']
    out = Path(a.home) / 'inputs' / record['job']
    files = {}
    if p['adapter']:
        if out.exists():
            shutil.rmtree(out)
        done = subprocess.run([a.adapter_python, '-I', a.adapter, p['package'], str(out), json.dumps(p['adapter'])],
                              capture_output=True, text=True, timeout=1800, env={**os.environ, 'CUDA_VISIBLE_DEVICES': ''})
        line = next((l for l in done.stdout.splitlines() if l.startswith('CONTROL_ADAPTER ')), None)
        result = json.loads(line.split(' ', 1)[1]) if line else {'ok': False, 'error': done.stderr[-500:]}
        if not result.get('ok'):
            raise ToolError(f'CONTROL_ADAPTER: {result.get("error")}')
        for channel in p['adapter']['channels']:
            files[f'{channel}_video'] = out / f'{channel}.mp4'
        files['adapter_receipt'] = out / 'adapter_receipt.json'
    if p['camera']:
        out.mkdir(parents=True, exist_ok=True)
        cams = json.loads((Path(p['package']) / 'cameras.json').read_text())
        lo, hi = p['frames'] or (cams['frames'][0]['frame'], cams['frames'][-1]['frame'])
        path = out / 'cameras.json'
        path.write_text(json.dumps({**cams, 'frames': [c for c in cams['frames'] if lo <= c['frame'] <= hi]}))
        files['camera'] = path
    for index, frame in enumerate(p['keyframes']):
        files[f'keyframe_{index}'] = Path(frame)
    return {name: {'path': str(path), 'sha256': sha256_file(path), 'bytes': path.stat().st_size} for name, path in files.items()}


def tool_submit(args, session):
    key = clean_key(args)
    b = backend(args['backend'])
    if key:
        with store_lock():
            path = key_path(key)
            if path.exists():
                held = json.loads(path.read_text())
                if held.get('backend') != b['id']:
                    raise ToolError(f'idempotency_key refused: it was used with backend {held.get("backend")}. Nothing was submitted.')
                return {**view(load_job(held['job'])), 'idempotent_replay': True}
    p = plan(args)
    if p['billing'] == 'paid' and not b.get('allow_paid_submission'):
        raise ToolError(f'PAID_BACKEND_REFUSED: {b["id"]} bills per job. Nothing was submitted. The user allows it in the registry '
                        '(allow_paid_submission), never a tool call.')
    job = f'vj-{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:6]}'
    record = {'job': job, 'backend': b['id'], 'kind': b['kind'], 'plan': p, 'session': session, 'intent': str(args.get('intent') or '')[:300],
              'client_job_id': str(uuid.uuid4()), 'created': now(), 'tool_version': VERSION, 'fixture': p['fixture'],
              'real_inference': not p['fixture'], 'attempts': 0}
    set_state(record, 'CREATED')
    (Path(a.home) / 'jobs').mkdir(parents=True, exist_ok=True)
    with store_lock():
        if key:
            path = key_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():                                   # another call took it while this one planned
                held = json.loads(path.read_text())
                return {**view(load_job(held['job'])), 'idempotent_replay': True}
            write_durable(path, {'job': job, 'backend': b['id'], 'created': now()})
            record['idempotency_key'] = key
        write_durable(job_path(job), record)
    try:
        inputs = make_inputs(record)
    except Exception as error:
        update_job(job, lambda r: set_state(r, 'FAILED', error=str(error)[:800], note='inputs could not be made; nothing was submitted'))
        raise
    update_job(job, lambda r: r.update(inputs=inputs))
    submit(job)
    return view(load_job(job))


def submit(job):
    """Upload the inputs and post the job: once. After a lost answer the job is RECOVERABLE and is found by its
    client_job_id; this function is never called twice for one job."""
    record = load_job(job)
    b = backend(record['backend'])
    if record['kind'] != 'remote':
        update_job(job, lambda r: set_state(r, 'FAILED', error=f'submission to {record["kind"]} backends is not implemented in {VERSION}: '
                                                               'only its capability discovery is', note='nothing was submitted'))
        raise ToolError(f'NOT_IMPLEMENTED: submitting to a {record["kind"]} backend; nothing was submitted')
    uploaded = {}
    try:
        for name, entry in record['inputs'].items():
            raw = Path(entry['path']).read_bytes()
            answer = remote_call(b, '/v1/inputs', raw=raw, headers={'content-type': 'application/octet-stream', 'x-content-sha256': entry['sha256']}, timeout=600)
            if answer.get('sha256') != entry['sha256']:
                raise ToolError(f'upload of {name}: the backend got {answer.get("sha256")}, sent {entry["sha256"]}')
            uploaded[name] = answer['input_id']
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        update_job(job, lambda r: set_state(r, 'FAILED', error=f'uploading inputs: {error}'[:800], note='no job was posted'))
        raise ToolError(f'uploading inputs to {b["id"]} failed ({error}); no job was posted')
    p = record['plan']
    body = {'client_job_id': record['client_job_id'], 'model': p['model'], 'mode': p['mode'], 'prompt': p['prompt'],
            'negative_prompt': p['negative_prompt'], 'inputs': uploaded,
            'params': {'fps': p['fps'], 'resolution': p['resolution'], 'frames': p['frame_count'], **p['params']}}
    update_job(job, lambda r: (r.update(uploaded=uploaded, attempts=r['attempts'] + 1, submitting_at=now())))
    try:
        answer = remote_call(b, '/v1/jobs', body=body, timeout=60)
    except urllib.error.HTTPError as error:
        detail = error.read().decode('utf8', 'replace')[:800]
        update_job(job, lambda r: set_state(r, 'FAILED', error=f'refused: {error.code} {detail}', note='the backend refused it'))
        raise ToolError(f'{b["id"]} refused the job: {error.code} {detail}')
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        update_job(job, lambda r: set_state(r, 'RECOVERABLE', error=f'the answer to the submission was lost: {error}'[:500],
                                            note=f'it may hold the job: {named("status")} finds it by client_job_id; never submit it again'))
        raise ToolError(f'{b["id"]} may have the job (its answer was lost). Do not submit again: {named("status")} job "{job}" finds it.')
    update_job(job, lambda r: set_state(r, REMOTE_STATE.get(answer.get('status'), 'QUEUED'), backend_job_id=answer['job_id']))


def settle(job):
    """Ask the backend where the job is and follow it; download and check its outputs when it is done. Looks only."""
    record = load_job(job)
    if record['state'] not in UNFINISHED or record['kind'] != 'remote':
        return record
    b = backend(record['backend'])
    try:
        if record.get('backend_job_id'):
            remote = remote_call(b, f'/v1/jobs/{urllib.parse.quote(record["backend_job_id"])}', timeout=20)
        else:
            found = remote_call(b, f'/v1/jobs?client_job_id={urllib.parse.quote(record["client_job_id"])}', timeout=20)
            remote = (found.get('jobs') or [None])[0]
            if remote is None:
                if record['state'] == 'RECOVERABLE':
                    return update_job(job, lambda r: r.update(checked=now(), check='the backend has no job with this client_job_id: '
                                                                                   'it never arrived. Submit a new job with a new key if it is still wanted.'))
                return record
            update_job(job, lambda r: r.update(backend_job_id=remote['job_id']))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return update_job(job, lambda r: r.update(checked=now(), check=f'backend not reachable: {error}'[:300]))
    state = REMOTE_STATE.get(remote.get('status'), record['state'])
    if state == 'VERIFYING':
        return verify(job, b, remote)
    if state != record['state'] or remote.get('progress') != record.get('progress'):
        record = update_job(job, lambda r: (set_state(r, state, error=remote.get('error')) if state != r['state'] else None,
                                            r.update(progress=remote.get('progress'), checked=now())))
    return record


def verify(job, b, remote):
    """Fetch each output, check its hash against what the backend says, keep it by content hash, probe it."""
    update_job(job, lambda r: set_state(r, 'VERIFYING') if r['state'] != 'VERIFYING' else None)
    store = Path(a.home) / 'media'
    store.mkdir(parents=True, exist_ok=True)
    outputs, problems = [], []
    for out in remote.get('outputs') or []:
        raw = remote_call(b, f'/v1/outputs/{urllib.parse.quote(out["output_id"])}', raw=b'', method='GET', timeout=600)
        digest = sha256_bytes(raw)
        if out.get('sha256') and out['sha256'] != digest:
            problems.append(f'{out["output_id"]}: sha256 {digest} but the backend said {out["sha256"]}')
            continue
        ext = {'video/mp4': '.mp4', 'image/png': '.png', 'video/webm': '.webm'}.get(out.get('mime'), '.bin')
        path = store / f'{digest[:16]}{ext}'
        if not path.exists():
            tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:6]}')
            tmp.write_bytes(raw)
            os.replace(tmp, path)
        outputs.append({'path': str(path), 'sha256': digest, 'bytes': len(raw), 'mime': out.get('mime'), 'probe': probe(path)})
    final = 'FAILED' if problems or not outputs else 'SUCCEEDED'
    return update_job(job, lambda r: set_state(r, final, outputs=outputs, backend_receipt=remote.get('receipt'), finished=now(),
                                               error='; '.join(problems) or (None if outputs else 'the backend reported no output')))


def probe(path):
    try:
        done = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name,width,height,nb_frames,r_frame_rate:format=duration',
                               '-of', 'json', str(path)], capture_output=True, text=True, timeout=60)
        info = json.loads(done.stdout or '{}')
        s = (info.get('streams') or [{}])[0]
        return {'codec': s.get('codec_name'), 'width': s.get('width'), 'height': s.get('height'), 'frames': int(s['nb_frames']) if s.get('nb_frames') else None,
                'fps': s.get('r_frame_rate'), 'duration_s': float((info.get('format') or {}).get('duration') or 0) or None}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def view(record):
    out = {k: record.get(k) for k in ('job', 'backend', 'state', 'progress', 'error', 'outputs', 'backend_job_id', 'client_job_id', 'fixture',
                                      'real_inference', 'created', 'finished', 'intent', 'check')}
    p = record.get('plan') or {}
    out['plan'] = {k: p.get(k) for k in ('model', 'mode', 'controls', 'dropped', 'fps', 'resolution', 'frame_count', 'package', 'package_manifest_sha256', 'keyframes')}
    out['inputs'] = {k: {'sha256': v['sha256'], 'bytes': v['bytes']} for k, v in (record.get('inputs') or {}).items()}
    if record.get('fixture'):
        out['label'] = 'FIXTURE: made by the local fixture backend, not by a video model; no real video inference happened'
    if record.get('state') in UNFINISHED:
        out['next'] = f'{named("status")} job "{record["job"]}" follows it; {named("cancel")} stops it.'
    return out


def tool_status(args, _):
    record = settle(args['job'])
    deadline = time.time() + min(float(args.get('wait_s') or 0), 600)
    while record['state'] in UNFINISHED and time.time() < deadline:
        time.sleep(POLL_EVERY)
        record = settle(args['job'])
    return view(record)


def tool_cancel(args, _):
    record = settle(args['job'])
    if record['state'] not in UNFINISHED:
        return {**view(record), 'note': 'already ended: nothing to cancel'}
    b = backend(record['backend'])
    if record.get('backend_job_id'):
        try:
            answer = remote_call(b, f'/v1/jobs/{urllib.parse.quote(record["backend_job_id"])}/cancel', body={}, timeout=20)
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
            raise ToolError(f'cancel did not reach {b["id"]}: {error}; the job may still run. {named("status")} follows it.')
        if answer.get('status') == 'cancelled':
            record = update_job(args['job'], lambda r: set_state(r, 'CANCELLED', cancel_reason=str(args.get('reason') or 'video_cancel')[:300], finished=now()))
        return view(record)
    record = update_job(args['job'], lambda r: set_state(r, 'CANCELLED', cancel_reason=str(args.get('reason') or 'video_cancel')[:300], finished=now(),
                                                         note='cancelled before the backend held it'))
    return view(record)


def tool_jobs(args, _):
    jobs = sorted((Path(a.home) / 'jobs').glob('vj-*.json'), reverse=True)[:int(args.get('limit', 20))]
    return {'jobs': [view(json.loads(p.read_text())) for p in jobs]}


def sweep():
    """At start: settle every job a dead server left unfinished. Looks only; never submits."""
    for path in sorted((Path(a.home) / 'jobs').glob('vj-*.json')):
        try:
            if json.loads(path.read_text()).get('state') in UNFINISHED:
                settle(path.stem)
        except Exception as error:
            print(f'video: settling {path.name}: {error}', file=sys.stderr)


# ---- MCP ---------------------------------------------------------------------------------------------------------------
KEY = {'type': 'string', 'description': 'Your name for this one job: calling again with it returns the same job and submits nothing.'}
PLAN_ARGS = {'backend': {'type': 'string'}, 'package': {'type': 'string', 'description': 'A validated Geometry Package directory.'},
             'keyframes': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Keyframe image paths (e.g. from the image worker).'},
             'mode': {'type': 'string', 'enum': ['text_to_video', 'image_to_video', 'video_to_video']},
             'controls': {'type': 'array', 'items': {'type': 'string', 'enum': [c for c in CAPABILITIES if c.endswith('_control')]}},
             'mask_instances': {'type': 'array', 'items': {'type': 'string'}}, 'prompt': {'type': 'string'}, 'negative_prompt': {'type': 'string'},
             'frames': {'type': 'array', 'items': {'type': 'integer'}, 'minItems': 2, 'maxItems': 2}, 'fps': {'type': 'number'},
             'resolution': {'type': 'array', 'items': {'type': 'integer'}}, 'model': {'type': 'string'}, 'allow_missing': {'type': 'boolean'},
             'params': {'type': 'object'}}
TOOLS = [
    (tool_capabilities, 'capabilities', 'What each registered video backend can do now, measured: a service states its models and capabilities; a ComfyUI is read for the video workflows whose nodes and models are all installed. Says when nothing real is available.', {'backend': {'type': 'string'}}, []),
    (tool_plan, 'plan', 'Plan a video job without submitting it: the model and capabilities used, which Geometry Package channels feed which controls at the backend\'s size and rate, what the backend lacks (MISSING_CAPABILITY), frame count.', PLAN_ARGS, ['backend']),
    (tool_submit, 'submit', 'Plan, make the control inputs (Control Adapter, CPU) and submit once. Returns the job; {status} follows it. Paid backends are refused unless the user allowed them in the registry. A fixture backend\'s result is labelled as not real inference.', {**PLAN_ARGS, 'intent': {'type': 'string'}, 'idempotency_key': KEY}, ['backend']),
    (tool_status, 'status', 'Where a job is, from its backend; downloads and hash-checks its outputs when done. wait_s (≤ 600) waits. A RECOVERABLE job (lost submit answer) is looked up by its client id, never submitted again.', {'job': {'type': 'string'}, 'wait_s': {'type': 'integer'}}, ['job']),
    (tool_cancel, 'cancel', 'Cancel a job at its backend.', {'job': {'type': 'string'}, 'reason': {'type': 'string'}}, ['job']),
    (tool_jobs, 'jobs', 'The latest video jobs with their state.', {'limit': {'type': 'integer'}}, []),
]
HANDLERS = {name: handler for handler, name, _, _, _ in TOOLS}


def invoke(name, args, session):
    if name not in HANDLERS:
        raise ToolError(f'unknown tool {name}')
    return HANDLERS[name](args, session)


def respond(message_id, result=None, error=None):
    body = {'jsonrpc': '2.0', 'id': message_id, **({'error': error} if error else {'result': result})}
    with write_lock:
        sys.stdout.write(json.dumps(body) + '\n')
        sys.stdout.flush()


def handle_call(message_id, params):
    session = (params.get('_meta') or {}).get('ai.opencode/sessionID')
    name, args = params.get('name'), params.get('arguments') or {}
    if name == 'submit' and args.get('idempotency_key') is None and (params.get('_meta') or {}).get('ai.opencode/idempotencyKey'):
        args = {**args, 'idempotency_key': params['_meta']['ai.opencode/idempotencyKey']}
    try:
        respond(message_id, {'content': [{'type': 'text', 'text': json.dumps(invoke(name, args, session), ensure_ascii=False)}]})
    except Exception as error:
        respond(message_id, {'isError': True, 'content': [{'type': 'text', 'text': f'{type(error).__name__}: {error}'}]})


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
            respond(message_id, {'protocolVersion': message.get('params', {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'video', 'version': VERSION}})
        elif method == 'tools/list':
            respond(message_id, {'tools': [{'name': n, 'description': d.replace('{status}', named('status')), 'inputSchema': {'type': 'object', 'properties': p, 'required': r}} for _, n, d, p, r in TOOLS]})
        elif method == 'ping':
            respond(message_id, {})
        elif method == 'tools/call':
            threading.Thread(target=handle_call, args=(message_id, message.get('params') or {}), daemon=True).start()
        else:
            respond(message_id, error={'code': -32601, 'message': 'method not found'})


def main():
    global a, PREFIX
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser()
    parser.add_argument('--backends', default=str(Path.home() / '.config/opencode/video-backends.json'))
    parser.add_argument('--devices', default=str(Path.home() / '.config/opencode/devices.json'))
    parser.add_argument('--home', default=str(Path.home() / '.local/share/opencode-video'))
    parser.add_argument('--adapter', default=str(here / 'control_adapter.py'), help='The Blender add-on\'s control_adapter.py.')
    parser.add_argument('--adapter-python', default=str(next(iter(sorted(Path.home().glob('.local/share/blender-*/[0-9]*/python/bin/python3.[0-9]*'))), 'python3')),
                        help='A Python with numpy and OpenImageIO: Blender\'s own.')
    parser.add_argument('--tool-prefix', default='video', help='The name this server has in OpenCode\'s configuration: its tools are <name>_status, ….')
    parser.add_argument('--call', nargs=2, metavar=('TOOL', 'JSON'))
    a = parser.parse_args()
    PREFIX = a.tool_prefix
    for sub in ('jobs', 'keys', 'inputs', 'media'):
        (Path(a.home) / sub).mkdir(parents=True, exist_ok=True)
    if a.call:
        print(json.dumps(invoke(a.call[0], json.loads(a.call[1]), None), ensure_ascii=False))
    else:
        threading.Thread(target=sweep, daemon=True).start()
        serve()


if __name__ == '__main__':
    main()
