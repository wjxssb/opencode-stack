#!/usr/bin/env python3
"""ComfyUI as OpenCode tools: discover nodes, build and edit graphs, run them, see the result, go back. Standard-library MCP over stdio.

  comfy_mcp.py --url http://127.0.0.1:18188 --home DIR                 serve MCP
  comfy_mcp.py --url ... --home DIR --call TOOL '{"json": "args"}'     one call, prints the result text

Every graph has numbered revisions and every run a receipt, so each change can answer: why, which node, how, what changed in
the picture, did it pass, and how to get back. Nothing is overwritten: restoring makes a new revision equal to an old one.
ComfyUI runs one job at a time, so concurrent agents queue there.
"""
import argparse, base64, copy, hashlib, json, math, mimetypes, random, re, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

UNET = 'flux3-image-klein-int8-convrot.safetensors'
TEXT_ENCODER = 'qwen3vl_4b_int8_convrot.safetensors'
VAE = 'flux2-vae.safetensors'
MAX_REFERENCES = 5
MIN_SIDE, MAX_SIDE = 64, 4096
JOB_TIMEOUT = 1700
# A job ComfyUI no longer knows about for this long was lost in a restart.
LOST_AFTER = 20
PREVIEW_SIDE = 2000
NAME = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

a = None
schemas = None


class ToolError(Exception):
    pass


def call(path, body=None, timeout=30, headers=None):
    data = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(a.url + path, data=data, headers=headers or {'content-type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def object_info():
    global schemas
    if schemas is None:
        schemas = json.loads(call('/object_info', timeout=120))
    return schemas


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def resolve_file(value):
    """A path, or media:<hash> for a file OpenCode archived."""
    if value.startswith('media:'):
        prefix = value[6:]
        matches = [p for p in Path(a.archive).glob(prefix + '*') if p.is_file()] if len(prefix) >= 12 else []
        if len(matches) != 1:
            raise ToolError(f'{value}: {len(matches)} archived files match')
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
        raise ToolError(f'graph {graph} has no revision {revision}; head is {head_of(graph)}')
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
    problems = []
    for node, body in nodes.items():
        if body.get('class_type') not in object_info():
            problems.append(f'node {node}: unknown class {body.get("class_type")}. Use the nodes tool to search.')
            continue
        for name, value in body.get('inputs', {}).items():
            check_value(body['class_type'], name, value, nodes, problems)
        info = object_info()[body['class_type']].get('input', {}).get('required', {})
        for name, spec in info.items():
            # Hidden and dynamic required inputs have their own spelling; a missing plain one fails only at run time otherwise.
            if name not in body.get('inputs', {}) and not any(key.startswith(name + '.') for key in body.get('inputs', {})) and not str(spec[0]).startswith('COMFY_'):
                problems.append(f'node {node} {body["class_type"]}: required input {name} is not set')
    return problems


def apply_ops(nodes, ops):
    nodes = copy.deepcopy(nodes)
    for index, op in enumerate(ops):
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
    return nodes


def klein_graph(prompt, width, height, steps, alpha, seed, references):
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
        reference = {'positive': ['4', 0], 'negative': ['5', 0], 'vae': ['3', 0], 'resolution': 'resize', 'resolution.megapixels': 1.0}
        for index, name in enumerate(references):
            nodes[f'2{index}'] = {'class_type': 'LoadImage', 'inputs': {'image': name}}
            reference[f'images.image{index}'] = [f'2{index}', 0]
        nodes['30'] = {'class_type': 'ReferenceMultiLatent', 'inputs': reference}
        nodes['8']['inputs']['positive'] = ['30', 0]
        nodes['8']['inputs']['negative'] = ['30', 1]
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
        return {'against': str(old), 'ssim': float(match.group(1))} if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def preview(path):
    """A view small enough to hand to a model; the file at `path` stays the full original."""
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / 'view.jpg'
        subprocess.run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-i', str(path), '-frames:v', '1', '-vf',
                        f"scale='min({PREVIEW_SIDE},iw)':'min({PREVIEW_SIDE},ih)':force_original_aspect_ratio=decrease", '-q:v', '2', str(target)], check=True, timeout=120)
        return target.read_bytes()


def run_graph(graph, revision, seed, new_seed, session, previews, intent):
    record = load_revision(graph, revision)
    nodes = copy.deepcopy(record['nodes'])
    if new_seed:
        seed = random.randrange(2**48)
    if seed is not None:
        for body in nodes.values():
            for name in ('seed', 'noise_seed'):
                if name in body.get('inputs', {}) and not is_link(body['inputs'][name]):
                    body['inputs'][name] = int(seed)
    runs = graph_dir(graph) / 'runs'
    runs.mkdir(exist_ok=True)
    run_id = f'{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:6]}'
    receipt = {'run': run_id, 'graph': graph, 'revision': record['revision'], 'intent': intent, 'seed': seed, 'session': session, 'started': now(), 'workflow_sha256': sha256(json.dumps(nodes, sort_keys=True).encode()),
               'backend': 'ComfyUI on V100', 'status': 'submitted'}
    started = time.time()

    def finish(status, **extra):
        receipt.update(status=status, seconds=round(time.time() - started, 1), finished=now(), **extra)
        (runs / f'{run_id}.json').write_text(json.dumps({**receipt, 'workflow': nodes}, ensure_ascii=False, indent=1))

    try:
        prompt_id = json.loads(call('/prompt', {'prompt': nodes, 'client_id': run_id}))['prompt_id']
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
    except (urllib.error.URLError, OSError) as error:
        finish('unreachable', error=str(error))
        raise ToolError(f'ComfyUI is not reachable at {a.url}: {error}')
    last_known = time.time()
    began_running = None
    while True:
        try:
            history = json.loads(call(f'/history/{prompt_id}')).get(prompt_id)
            status = (history or {}).get('status', {})
            if status.get('status_str') == 'error':
                failures = [m[1] for m in status.get('messages', []) if m[0] == 'execution_error']
                detail = '; '.join(f'node {f.get("node_id")} {f.get("node_type")}: {f.get("exception_type", "")} {f.get("exception_message", "").strip()}' for f in failures) or 'unknown failure'
                finish('failed', error=detail[:1500], comfy_prompt_id=prompt_id)
                raise ToolError(f'Failed at {detail[:1500]}. Run {run_id}, revision {record["revision"]}.')
            if status.get('completed'):
                break
            known, running = known_to_comfy(prompt_id)
            if known:
                last_known = time.time()
            if running and began_running is None:
                began_running = time.time()
        except (urllib.error.URLError, OSError):
            pass
        if time.time() - last_known > LOST_AFTER:
            finish('lost', comfy_prompt_id=prompt_id)
            raise ToolError('ComfyUI lost the job, probably in a restart. Nothing was saved; run again.')
        if time.time() - started > JOB_TIMEOUT:
            finish('timeout', comfy_prompt_id=prompt_id)
            raise ToolError(f'Not finished after {JOB_TIMEOUT}s; it may still be queued behind other jobs. Run {run_id}.')
        time.sleep(1)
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
                path = store / f'{digest}{Path(item["filename"]).suffix or ".png"}'
                if not path.exists():
                    path.write_bytes(raw)
                width, height = probe(path)
                entry = {'node': node, 'kind': key, 'path': str(path), 'sha256': digest, 'bytes': len(raw), 'width': width, 'height': height}
                if node in earlier and earlier[node] != str(path) and Path(earlier[node]).exists():
                    entry['change_since_previous_run'] = compare(earlier[node], path)
                elif node in earlier and earlier[node] == str(path):
                    entry['change_since_previous_run'] = {'identical': True}
                outputs.append(entry)
    if not outputs:
        finish('no_output', comfy_prompt_id=prompt_id)
        raise ToolError(f'The graph ran but saved nothing. Add a SaveImage or SaveVideo node. Run {run_id}.')
    messages = (history.get('status') or {}).get('messages', [])
    cached = next((m[1].get('nodes', []) for m in messages if m[0] == 'execution_cached'), [])
    finish('completed', comfy_prompt_id=prompt_id, outputs=outputs, queue_wait_s=round((began_running or started) - started, 1), cached_nodes=cached)
    views = []
    for entry in outputs[:previews]:
        if entry['path'].rsplit('.', 1)[-1].lower() in ('png', 'jpg', 'jpeg', 'webp', 'tif', 'tiff'):
            views.append(preview(entry['path']))
    return receipt, views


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


def klein_from_args(args):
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
    return klein_graph(prompt, width, height, steps, alpha, seed, [upload_file(str(value))['input_name'] for value in references])


def tool_graph_new(args, session):
    intent = str(args.get('intent') or '').strip()
    if not intent:
        raise ToolError('intent is required: say why this graph exists')
    nodes = args.get('graph') or klein_from_args(args)
    nodes = {str(node): body for node, body in nodes.items()}
    problems = validate(nodes)
    if problems:
        raise ToolError('The graph is not valid: ' + '; '.join(problems[:12]))
    record = new_graph(args.get('name'), intent, nodes, session)
    return {'graph': record['graph'], 'revision': 1, 'nodes': summary(nodes)}


def summary(nodes):
    return {node: {'class': body['class_type'], 'inputs': {k: (v if is_link(v) or len(json.dumps(v)) < 120 else json.dumps(v, ensure_ascii=False)[:117] + '...') for k, v in body.get('inputs', {}).items()}} for node, body in nodes.items()}


def tool_graph_show(args, _):
    record = load_revision(args['graph'], args.get('revision'))
    return {'graph': args['graph'], 'revision': record['revision'], 'head': head_of(args['graph']), 'intent': record['intent'], 'nodes': summary(record['nodes']) if not args.get('full') else record['nodes']}


def tool_graph_edit(args, session):
    graph = args['graph']
    intent = str(args.get('intent') or '').strip()
    if not intent:
        raise ToolError('intent is required: say why this change is being made')
    head = head_of(graph)
    expected = args.get('expected_revision')
    if expected is None or int(expected) != head:
        raise ToolError(f'Stale edit: expected_revision {expected} but head is {head}. Look at the graph again.')
    record = load_revision(graph, head)
    ops = args.get('ops') or []
    if not ops:
        raise ToolError('ops is empty')
    nodes = apply_ops(record['nodes'], ops)
    problems = validate(nodes)
    if problems:
        raise ToolError('Not saved, the result would not be valid: ' + '; '.join(problems[:12]))
    diff = diff_nodes(record['nodes'], nodes)
    if not diff:
        raise ToolError('Those ops change nothing.')
    saved = save_revision(graph, nodes, intent, ops, diff, session, head)
    return {'graph': graph, 'revision': saved['revision'], 'parent': head, 'changed': diff}


def tool_graph_run(args, session):
    views_wanted = int(args.get('previews', 2))
    receipt, views = run_graph(args['graph'], args.get('revision'), args.get('seed'), bool(args.get('new_seed')), session, views_wanted, args.get('intent'))
    return receipt, views


def tool_generate(args, session):
    intent = str(args.get('intent') or args.get('prompt') or '')[:300]
    record = new_graph(args.get('name') or 'image', intent, klein_from_args(args), session)
    receipt, views = run_graph(record['graph'], None, None, False, session, 1, intent)
    return receipt, views


def tool_run_verdict(args, session):
    path = graph_dir(args['graph']) / 'runs' / f'{args["run"]}.json'
    if not path.exists():
        raise ToolError(f'no run {args["run"]} on graph {args["graph"]}')
    record = json.loads(path.read_text())
    verdict = {'passed': bool(args['passed']), 'defects': args.get('defects') or [], 'note': args.get('note'), 'session': session, 'at': now()}
    record.setdefault('verdicts', []).append(verdict)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1))
    return {'run': args['run'], 'revision': record.get('revision'), 'verdict': verdict}


def tool_graph_history(args, _):
    graph = args['graph']
    revisions = []
    for path in sorted((graph_dir(graph) / 'revisions').glob('*.json')):
        record = json.loads(path.read_text())
        revisions.append({'revision': record['revision'], 'intent': record['intent'], 'changed': record['diff'][:12], 'created': record['created']})
    runs = []
    for path in sorted((graph_dir(graph) / 'runs').glob('*.json')) if (graph_dir(graph) / 'runs').exists() else []:
        record = json.loads(path.read_text())
        runs.append({key: record.get(key) for key in ('run', 'revision', 'status', 'seed', 'seconds', 'error', 'verdicts')} | {'outputs': [{k: e.get(k) for k in ('path', 'width', 'height', 'change_since_previous_run')} for e in record.get('outputs', [])]})
    return {'graph': graph, 'head': head_of(graph), 'revisions': revisions, 'runs': runs}


def tool_graph_restore(args, session):
    graph = args['graph']
    intent = str(args.get('intent') or '').strip()
    if not intent:
        raise ToolError('intent is required: say why you are going back')
    target = load_revision(graph, args['revision'])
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
TOOLS = [
    (tool_generate, 'generate_image', 'One image with FLUX 3 Image Klein on the V100, as a new editable graph; the result names the graph to keep working on with graph_edit and graph_run. Describe the picture in full sentences: subject, setting, light, style, any text in quotes. With references the prompt is an edit instruction on those images. Any size up to 4096; bigger is much slower. Queues behind other image jobs.',
     {'prompt': {'type': 'string'}, 'references': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_REFERENCES, 'description': 'Image paths or media:<hash> refs to edit or combine.'}, 'width': {'type': 'integer'}, 'height': {'type': 'integer'},
      'seed': {'type': 'integer', 'description': 'Repeat a result; leave out for a new one.'}, 'steps': {'type': 'integer', 'minimum': 1, 'maximum': 64}, 'alpha': {'type': 'number', 'description': 'Timestep shift, default 16.'}, 'name': {'type': 'string'}, 'intent': {'type': 'string', 'description': 'Why this image is being made.'}}, ['prompt']),
    (tool_nodes, 'nodes', 'Find ComfyUI nodes. query searches names, categories and descriptions; name gives one node\'s inputs and outputs.', {'query': {'type': 'string'}, 'name': {'type': 'string'}, 'limit': {'type': 'integer'}}, []),
    (tool_models, 'models', 'List the model files installed for ComfyUI, by folder.', {'folder': {'type': 'string'}}, []),
    (tool_upload, 'upload', 'Put an image into ComfyUI\'s input folder. The returned input_name goes in a LoadImage node.', {'path': {'type': 'string', 'description': 'A path or media:<hash>.'}}, ['path']),
    (tool_graph_new, 'graph_new', 'Start a graph: from the Klein arguments (prompt, width, height, steps, alpha, seed, references) or from graph, a ComfyUI API-format node map. Does not run it.',
     {'name': {'type': 'string'}, 'intent': {'type': 'string'}, 'graph': {'type': 'object'}, 'prompt': {'type': 'string'}, 'width': {'type': 'integer'}, 'height': {'type': 'integer'}, 'steps': {'type': 'integer'}, 'alpha': {'type': 'number'}, 'seed': {'type': 'integer'}, 'references': {'type': 'array', 'items': {'type': 'string'}}}, ['intent']),
    (tool_graph_show, 'graph_show', 'Show a graph revision: every node, its class and inputs. A two-item list like ["4", 0] is a link to output 0 of node 4.', {'graph': {'type': 'string'}, 'revision': REVISION, 'full': {'type': 'boolean'}}, ['graph']),
    (tool_graph_edit, 'graph_edit', 'Change a graph, saved as a new revision after checking node classes, input names, link types and choices. Each op is one of: {"op":"set","node":"4","input":"text","value":"..."}; {"op":"set","node":"20","input":"image","file":"/path.png"} uploads the file; {"op":"connect","node":"8","input":"positive","from":"30","output":0}; {"op":"add","node":"31","class_type":"...","inputs":{}}; {"op":"remove","node":"31"}; {"op":"unset","node":"31","input":"x"}; {"op":"import","from_graph":"id","prefix":"b"} copies another graph in, with its node ids prefixed, to compose them. Returns exactly what changed.',
     {'graph': {'type': 'string'}, 'expected_revision': {'type': 'integer', 'description': 'The revision you looked at. A newer head refuses the edit.'}, 'intent': {'type': 'string', 'description': 'Why: the defect or goal this addresses.'}, 'ops': {'type': 'array', 'items': {'type': 'object'}}}, ['graph', 'expected_revision', 'intent', 'ops']),
    (tool_graph_run, 'graph_run', 'Run a graph revision and return its images, full-size paths and a receipt, with how much each output changed since the previous run. The view is at most 2000 px; to check detail, read the path with regions. The same seed and revision give the same picture. seed sets every sampler; new_seed picks a new one.',
     {'graph': {'type': 'string'}, 'revision': REVISION, 'seed': {'type': 'integer'}, 'new_seed': {'type': 'boolean'}, 'previews': {'type': 'integer', 'description': 'How many outputs to view, default 2.'}, 'intent': {'type': 'string'}}, ['graph']),
    (tool_run_verdict, 'run_verdict', 'Record what you found looking at a run: whether it passed and which defects it has. Goes into the graph history.', {'graph': {'type': 'string'}, 'run': {'type': 'string'}, 'passed': {'type': 'boolean'}, 'defects': {'type': 'array', 'items': {'type': 'string'}}, 'note': {'type': 'string'}}, ['graph', 'run', 'passed']),
    (tool_graph_history, 'graph_history', 'Every revision of a graph with why and what changed, and every run with its result and verdicts.', {'graph': {'type': 'string'}}, ['graph']),
    (tool_graph_restore, 'graph_restore', 'Go back: makes a new revision equal to an earlier one. Nothing is lost.', {'graph': {'type': 'string'}, 'revision': {'type': 'integer'}, 'intent': {'type': 'string'}}, ['graph', 'revision', 'intent']),
    (tool_graph_export, 'graph_export', 'Write a graph revision to a file as an editable ComfyUI API-format workflow.', {'graph': {'type': 'string'}, 'revision': REVISION, 'path': {'type': 'string'}}, ['graph', 'path']),
]
HANDLERS = {name: handler for handler, name, _, _, _ in TOOLS}


def invoke(name, args, session):
    if name not in HANDLERS:
        raise ToolError(f'unknown tool {name}')
    return HANDLERS[name](args, session)


def result_content(outcome):
    if isinstance(outcome, tuple):
        receipt, views = outcome
        return [{'type': 'text', 'text': json.dumps(receipt, ensure_ascii=False)}] + [{'type': 'image', 'data': base64.b64encode(view).decode(), 'mimeType': 'image/jpeg'} for view in views]
    return [{'type': 'text', 'text': json.dumps(outcome, ensure_ascii=False)}]


def respond(message_id, result=None, error=None):
    body = {'jsonrpc': '2.0', 'id': message_id, **({'error': error} if error else {'result': result})}
    sys.stdout.write(json.dumps(body) + '\n')
    sys.stdout.flush()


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
            respond(message_id, {'protocolVersion': message.get('params', {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'comfy', 'version': '0.2.0'}})
        elif method == 'tools/list':
            respond(message_id, {'tools': [{'name': name, 'description': about, 'inputSchema': {'type': 'object', 'properties': properties, 'required': required}} for _, name, about, properties, required in TOOLS]})
        elif method == 'ping':
            respond(message_id, {})
        elif method == 'tools/call':
            params = message.get('params') or {}
            session = (params.get('_meta') or {}).get('ai.opencode/sessionID')
            try:
                respond(message_id, {'content': result_content(invoke(params.get('name'), params.get('arguments') or {}, session))})
            except (ToolError, KeyError, ValueError, TypeError, OSError, urllib.error.URLError) as error:
                respond(message_id, {'isError': True, 'content': [{'type': 'text', 'text': f'{type(error).__name__}: {error}'}]})
        else:
            respond(message_id, error={'code': -32601, 'message': 'method not found'})


def main():
    global a
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', default='http://127.0.0.1:18188')
    parser.add_argument('--home', default=str(Path.home() / '.local/share/opencode-comfy'))
    parser.add_argument('--archive', default=str(Path.home() / '.local/share/opencode/media-archive'))
    parser.add_argument('--width', type=int, default=1248)
    parser.add_argument('--height', type=int, default=1248)
    parser.add_argument('--call', nargs=2, metavar=('TOOL', 'JSON'))
    a = parser.parse_args()
    Path(a.home).mkdir(parents=True, exist_ok=True)
    (Path(a.home) / 'graphs').mkdir(exist_ok=True)
    if a.call:
        outcome = invoke(a.call[0], json.loads(a.call[1]), None)
        print(json.dumps(outcome[0] if isinstance(outcome, tuple) else outcome, ensure_ascii=False))
    else:
        serve()


if __name__ == '__main__':
    main()
