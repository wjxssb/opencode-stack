#!/usr/bin/env python3
"""One picture from FLUX 3 Klein on the V100, for OpenCode's figure tools. Runs on the host that has the card.

The workstation calls it over ssh with one JSON object on stdin and reads one JSON object from stdout:

  in : {"prompt": str, "width": int, "height": int, "seed": int, "steps": int,
        "references": [{"name": str, "data": base64}, ...]}        (references: pictures to edit or to follow)
  out: {"ok": true, "image": base64 PNG, "seconds": float, "seed": int, "width": int, "height": int,
        "vram_peak_mib": int, "others_mib": int, "watts_mean": float, "celsius_max": int, "started_service": bool}
       {"ok": false, "code": "...", "message": "one sentence a person can act on"}

`{"check": true}` answers the card's state and whether a job could start, and starts nothing.

The card is shared. Speech recognition and retrieval stay resident on it (about 7.8 GiB) and come first:
- ComfyUI runs as its own unit, started only for a job, with --vram-headroom so it keeps that much of the card free
  at all times. Its dynamic loading moves the text encoder (4.6 GiB) and the image model (6.1 GiB) through the
  memory that is left, one after the other; system RAM holds whichever is not on the card.
- After a job the models leave the card (/free), and the unit stops after IDLE_STOP_S without another job.
- One job at a time (a lock); no job while the user's training runs, while the card is hot, or when it is lost.
"""
import base64, fcntl, json, math, mimetypes, os, random, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

URL = 'http://127.0.0.1:8188'
UNIT = 'opencode-figures-comfy.service'
IDLE_UNIT = 'opencode-figures-idle'
IDLE_STOP_S = 600
COMFY = Path('/srv/homelab-bulk/comfyui')
UNET, TEXT_ENCODER, VAE = 'flux3-image-klein-int8-convrot.safetensors', 'qwen3vl_4b_int8_convrot.safetensors', 'flux2-vae.safetensors'
PREFIX = 'opencode-figures/fig'
# The card's own limits are 83 (max operating) and 87 (slowdown); the speech guard stops at 86.
HOT_C, COOL_C, COOL_WAIT_S = 82, 76, 90
TRAINING = 'opencode-figures-no-training-job'  # a training job's argv word: pictures wait while it runs
JOB_TIMEOUT_S = 600


def say(message):
    """A progress line for the caller (stdout carries the one JSON answer)."""
    sys.stderr.write('@progress ' + message + '\n')
    sys.stderr.flush()


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def smi(query, kind='gpu'):
    run = subprocess.run(['nvidia-smi', f'--query-{kind}={query}', '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=20)
    if run.returncode != 0:
        raise Refused('GPU_LOST', 'The V100 does not answer (nvidia-smi failed); it needs a look on the host before any picture can be made.')
    return [[cell.strip() for cell in line.split(',')] for line in run.stdout.strip().splitlines() if line.strip()]


def card():
    used, total, celsius, watts = smi('memory.used,memory.total,temperature.gpu,power.draw')[0]
    return {'used_mib': int(used), 'total_mib': int(total), 'celsius': int(celsius), 'watts': float(watts)}


def comfy_pid():
    run = subprocess.run(['systemctl', '--user', 'show', UNIT, '-p', 'MainPID', '--value'], capture_output=True, text=True)
    return int(run.stdout.strip() or 0)


def others_mib():
    """Memory other processes hold on the card: what a job has to leave alone."""
    own = comfy_pid()
    return sum(int(mib) for pid, mib in smi('pid,used_memory', 'compute-apps') if int(pid) != own)


def call(path, body=None, timeout=60, headers=None):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    request = urllib.request.Request(URL + path, data=data, headers=headers or {'content-type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def answering():
    try:
        call('/system_stats', timeout=5)
        return True
    except (OSError, urllib.error.URLError):
        return False


def active():
    return subprocess.run(['systemctl', '--user', 'is-active', '--quiet', UNIT]).returncode == 0


def training():
    """Whether the user's training job runs: a Python process whose command line names it. (`pgrep -f` matched any command
    line that holds the word: an editor on its files, a grep for it, a shell that had it as an argument.)"""
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            words = (entry / 'cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        if words and b'python' in os.path.basename(words[0]) and any(TRAINING.encode() in word for word in words[1:]):
            return True
    return False


def guards():
    if training():
        raise Refused('RESOURCE_BLOCKED', 'A training job is using the V100; pictures wait until it has finished.')
    state = card()
    waited = 0
    while state['celsius'] >= (HOT_C if not waited else COOL_C):
        if not waited:
            say(f"waiting for the card to cool from {state['celsius']} °C")
        if waited >= COOL_WAIT_S:
            raise Refused('GPU_HOT', f"The V100 is at {state['celsius']} °C and did not cool below {COOL_C} °C in {COOL_WAIT_S} s; try again in a few minutes.")
        time.sleep(5)
        waited += 5
        state = card()
    return state


def ensure_service():
    """ComfyUI answering; True when this job had to start it."""
    subprocess.run(['systemctl', '--user', 'stop', IDLE_UNIT + '.timer'], capture_output=True)
    if active() and answering():
        return False
    say('starting the image model')
    run = subprocess.run(['systemctl', '--user', 'start', UNIT], capture_output=True, text=True)
    if run.returncode != 0:
        raise Refused('SERVICE_DOWN', f'The picture service did not start: {run.stderr.strip()[:300]}')
    deadline = time.time() + 120
    while time.time() < deadline:
        if answering():
            return True
        if not active():
            break
        time.sleep(1)
    raise Refused('SERVICE_DOWN', f'The picture service ({UNIT}) did not answer within 120 s after starting.')


def arm_idle_stop():
    """The unit stops IDLE_STOP_S after the last job: an idle ComfyUI still holds about 0.4 GiB of the card."""
    subprocess.run(['systemctl', '--user', 'stop', IDLE_UNIT + '.timer'], capture_output=True)
    subprocess.run(['systemctl', '--user', 'reset-failed', IDLE_UNIT + '.service'], capture_output=True)
    subprocess.run(['systemd-run', '--user', '--quiet', '--unit', IDLE_UNIT, f'--on-active={IDLE_STOP_S}', 'systemctl', '--user', 'stop', UNIT], capture_output=True)


def upload(name, data):
    boundary = uuid.uuid4().hex
    kind = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\nContent-Type: {kind}\r\n\r\n'.encode() + data
            + f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--{boundary}--\r\n'.encode())
    answer = json.loads(call('/upload/image', body, headers={'content-type': f'multipart/form-data; boundary={boundary}'}))
    return answer['name'] if not answer.get('subfolder') else f"{answer['subfolder']}/{answer['name']}"


def png_size(data):
    """(width, height) of a PNG from its header, or None for anything else."""
    if len(data) < 24 or data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        return None
    return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')


def graph(prompt, width, height, steps, seed, references, keep_reference_size=False):
    """The graph of the official Klein workflow without its prompt upsampler (the calling model writes the caption).
    keep_reference_size: the references come at the size the model is to take them at (the caller fitted them, once, to the
    canvas's own grid), so the node encodes them as they are instead of resizing them to one megapixel again."""
    shift = math.log(16.0)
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
        '10': {'class_type': 'SaveImage', 'inputs': {'images': ['9', 0], 'filename_prefix': PREFIX}},
    }
    if max(width, height) > 1536:
        # Decoding a large latent whole is what runs out of memory first; tiles give the same picture for less.
        nodes['9'] = {'class_type': 'VAEDecodeTiled', 'inputs': {'samples': ['8', 0], 'vae': ['3', 0], 'tile_size': 1024, 'overlap': 128, 'temporal_size': 64, 'temporal_overlap': 8}}
    if references:
        reference = {'positive': ['4', 0], 'negative': ['5', 0], 'vae': ['3', 0],
                     **({'resolution': 'keep resolution'} if keep_reference_size else {'resolution': 'resize', 'resolution.megapixels': 1.0})}
        for index, name in enumerate(references):
            nodes[f'2{index}'] = {'class_type': 'LoadImage', 'inputs': {'image': name}}
            reference[f'images.image{index}'] = [f'2{index}', 0]
        nodes['30'] = {'class_type': 'ReferenceMultiLatent', 'inputs': reference}
        nodes['8']['inputs']['positive'] = ['30', 0]
        nodes['8']['inputs']['negative'] = ['30', 1]
    return nodes


class Sampler(threading.Thread):
    """The card once a second while the job runs: the peak the job reached and what it drew."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.peak, self.watts, self.celsius = 0, [], 0

    def run(self):
        while not self.stop.wait(1.0):
            try:
                state = card()
            except (Refused, OSError, subprocess.SubprocessError, ValueError):
                continue
            self.peak = max(self.peak, state['used_mib'])
            self.watts.append(state['watts'])
            self.celsius = max(self.celsius, state['celsius'])


def run_job(job):
    prompt = str(job.get('prompt') or '').strip()
    if not prompt:
        raise Refused('INVALID', 'prompt is empty')
    width, height, steps = int(job.get('width', 1024)), int(job.get('height', 1024)), int(job.get('steps', 16))
    if width % 16 or height % 16 or not 256 <= width <= 2048 or not 256 <= height <= 2048 or width * height > 2048 * 1280:
        raise Refused('INVALID', 'width and height must be multiples of 16 between 256 and 2048, at most about 2.6 megapixels together')
    if not 4 <= steps <= 32:
        raise Refused('INVALID', 'steps must be between 4 and 32')
    seed = int(job['seed']) if job.get('seed') is not None else random.randrange(2 ** 48)
    references = job.get('references') or []
    if len(references) > 4:
        raise Refused('INVALID', 'at most 4 reference pictures')
    guards()
    started = ensure_service()
    names = []
    if references:
        say(f"sending {len(references)} reference picture{'s' if len(references) > 1 else ''}")
    sizes = []
    for index, reference in enumerate(references):
        suffix = Path(str(reference.get('name') or 'ref.png')).suffix.lower() or '.png'
        data = base64.b64decode(reference['data'])
        sizes.append(png_size(data))
        names.append(upload(f'opencode-figures-{uuid.uuid4().hex[:16]}-{index}{suffix}', data))
    # Kept as they come only when the caller says they are at their size and each is one the model takes (a PNG of at most
    # about 1.2 megapixels): anything else is resized to one megapixel here, as it always was.
    keep = job.get('reference_size') == 'keep' and bool(sizes) and all(size and size[0] * size[1] <= 1_260_000 for size in sizes)
    sampler = Sampler()
    sampler.start()
    begun = time.time()
    try:
        try:
            prompt_id = json.loads(call('/prompt', {'prompt': graph(prompt, width, height, steps, seed, names, keep), 'client_id': uuid.uuid4().hex}))['prompt_id']
        except urllib.error.HTTPError as error:
            raise Refused('REFUSED_BY_SERVICE', error.read().decode(errors='replace')[:600])
        say('drawing')
        told = time.time()
        while True:
            if time.time() - told >= 5:
                told = time.time()
                say(f'drawing · {round(told - begun)} s')
            history = json.loads(call(f'/history/{prompt_id}')).get(prompt_id)
            status = (history or {}).get('status', {})
            if status.get('completed'):
                break
            if status.get('status_str') == 'error':
                detail = json.dumps(status.get('messages', status))[:600]
                code = 'OUT_OF_MEMORY' if 'out of memory' in detail.lower() or 'OOM' in detail else 'JOB_FAILED'
                raise Refused(code, f'The picture job failed: {detail}')
            if time.time() - begun > JOB_TIMEOUT_S:
                call('/interrupt', {})
                raise Refused('TIMEOUT', f'The picture job did not finish in {JOB_TIMEOUT_S} s and was cancelled.')
            time.sleep(0.5)
        seconds = time.time() - begun
        say('fetching the picture')
        image = next(item for node in history['outputs'].values() for item in node.get('images', []))
        query = urllib.parse.urlencode({'filename': image['filename'], 'subfolder': image.get('subfolder', ''), 'type': image.get('type', 'output')})
        data = call(f'/view?{query}', timeout=120)
    finally:
        sampler.stop.set()
        sampler.join(timeout=3)
        # The models leave the card at once; the pictures leave the host's disk (the workstation keeps the result).
        try:
            call('/free', {'unload_models': True, 'free_memory': True}, timeout=30)
        except (OSError, urllib.error.URLError):
            pass
        for name in names:
            (COMFY / 'ComfyUI/input' / name).unlink(missing_ok=True)
        arm_idle_stop()
    (COMFY / 'output' / image.get('subfolder', '') / image['filename']).unlink(missing_ok=True)
    return {'ok': True, 'image': base64.b64encode(data).decode(), 'seconds': round(seconds, 1), 'seed': seed, 'width': width, 'height': height, 'steps': steps,
            'vram_peak_mib': sampler.peak, 'others_mib': others_mib(), 'watts_mean': round(sum(sampler.watts) / len(sampler.watts), 1) if sampler.watts else None,
            'celsius_max': sampler.celsius, 'started_service': started}


def check():
    state = card()
    blocked = training()
    return {'ok': True, 'card': state, 'others_mib': others_mib(), 'service_active': active(), 'training': blocked,
            'ready': not blocked and state['celsius'] < HOT_C, 'models': all((COMFY / 'ComfyUI/models' / folder / name).exists() for folder, name in
                                                                              (('diffusion_models', UNET), ('text_encoders', TEXT_ENCODER), ('vae', VAE)))}


def main():
    try:
        job = json.loads(sys.stdin.read() or '{}')
        if job.get('check'):
            answer = check()
        else:
            lock = open(Path(os.environ.get('XDG_RUNTIME_DIR', '/tmp')) / 'opencode-figures.lock', 'w')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # Another picture is being made: wait for it rather than fight over the card.
                say('waiting for another picture to finish')
                deadline = time.time() + JOB_TIMEOUT_S
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.time() > deadline:
                            raise Refused('BUSY', 'Another picture job held the card for too long; try again.')
                        time.sleep(1)
            answer = run_job(job)
    except Refused as refusal:
        answer = {'ok': False, 'code': refusal.code, 'message': str(refusal)}
    except Exception as error:  # the caller reads one JSON object whatever happened
        answer = {'ok': False, 'code': 'RUNNER_ERROR', 'message': f'{type(error).__name__}: {error}'[:600]}
    sys.stdout.write(json.dumps(answer))


if __name__ == '__main__':
    main()
