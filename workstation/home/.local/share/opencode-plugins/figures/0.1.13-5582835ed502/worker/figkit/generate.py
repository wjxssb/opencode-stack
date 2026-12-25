"""A generated or edited picture: FLUX 3 Klein on the V100, reached over ssh (see remote/figgen.py)."""
from __future__ import annotations

import base64, io, json, os, subprocess, threading
from pathlib import Path

from PIL import Image, ImageCms, ImageOps, ImageStat

from . import store
from .store import FigureError

HOST = os.environ.get('OPENCODE_FIGURES_HOST', 'deb')
RUNNER = os.environ.get('OPENCODE_FIGURES_RUNNER', '/srv/homelab-bulk/comfyui/opencode-figures/current/figgen.py')
TIMEOUT_S = 900
SIZES = {'square': (1024, 1024), 'landscape': (1216, 832), 'portrait': (832, 1216), 'wide': (1344, 768), 'tall': (768, 1344), 'small': (768, 768)}


def _remote(job: dict) -> dict:
    """One request to the runner; its progress lines are passed on as they come."""
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15', HOST, 'python3', RUNNER]
    if not job.get('check'):
        store.progress(f'asking the picture host ({HOST})')
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    other: list[bytes] = []

    def relay():
        for line in process.stderr:
            if line.startswith(b'@progress '):
                store.progress(line[10:].decode(errors='replace').strip())
            else:
                other.append(line)

    reader = threading.Thread(target=relay, daemon=True)
    reader.start()
    expired = threading.Event()

    def expire():
        expired.set()
        process.kill()

    timer = threading.Timer(TIMEOUT_S, expire)
    timer.start()
    try:
        try:
            process.stdin.write(json.dumps(job).encode())
            process.stdin.close()
        except BrokenPipeError:
            pass
        out = process.stdout.read()
        process.wait()
    finally:
        timer.cancel()
    reader.join(timeout=2)
    if expired.is_set():
        raise FigureError(f'The picture host did not answer within {TIMEOUT_S} s.', 'timeout')
    try:
        answer = json.loads(out)
    except ValueError:
        detail = b''.join(other).decode(errors='replace').strip()[-300:]
        raise FigureError(f'The picture host ({HOST}) could not be reached or gave no answer: {detail or "no output"}', 'environment')
    if not answer.get('ok'):
        code = answer.get('code', 'FAILED')
        kind = {'INVALID': 'invalid_arguments', 'RESOURCE_BLOCKED': 'held', 'GPU_HOT': 'held', 'BUSY': 'held', 'TIMEOUT': 'timeout'}.get(code, 'environment')
        raise FigureError(f"{code}: {answer.get('message', 'the picture was not made')}", kind)
    return answer


def _seen(image: Image.Image) -> Image.Image:
    """The picture as a person sees it, in the 8-bit sRGB the model reads (media audit 2026-12-03; the workstation's own
    path to its vision model prepares pictures the same way before the model looks):
    - upright: a phone photo's pixels lie on their side beside a tag that says how to turn them. The edit was made on the
      picture sideways and came back sideways;
    - 16-bit and float pictures scaled to 8 bits: converted directly, a mid grey came out white;
    - its colour profile applied: a wide-gamut picture's numbers mean other colours in sRGB;
    - transparency on a ground: converted directly, what is stored under a transparent area showed (black, or a palette's
      hidden colour) where a logo or an exported diagram has its background."""
    image = ImageOps.exif_transpose(image)
    if image.mode in ('I;16', 'I;16L', 'I;16B', 'I;16N'):
        image = image.convert('I').point(lambda value: value * (1 / 257)).convert('L')
    elif image.mode == 'I':
        low, high = image.getextrema()
        image = image.point(lambda value: value * (1 / 257)).convert('L') if high > 255 else image.convert('L')
    elif image.mode == 'F':
        low, high = image.getextrema()
        span = (high - low) or 1.0
        image = image.point(lambda value: (value - low) * (255 / span)).convert('L')
    profile = image.info.get('icc_profile')
    if profile and image.mode in ('RGB', 'RGBA', 'L', 'CMYK'):
        try:
            image = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(io.BytesIO(profile)), ImageCms.createProfile('sRGB'),
                                              outputMode='RGBA' if image.mode == 'RGBA' else 'RGB')
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass  # an unreadable profile: the numbers as they are
    if image.mode == 'P' and 'transparency' in image.info or image.mode in ('RGBA', 'LA', 'PA'):
        rgba = image.convert('RGBA')
        alpha = rgba.getchannel('A')
        if alpha.getextrema()[0] < 255:
            # White, unless what shows is itself light (a white logo, light text): then a dark ground.
            shown = ImageStat.Stat(rgba.convert('L'), mask=alpha.point(lambda value: 255 if value > 127 else 0))
            ground = (32, 32, 32, 255) if shown.count[0] and shown.mean[0] > 170 else (255, 255, 255, 255)
            image = Image.alpha_composite(Image.new('RGBA', rgba.size, ground), rgba)
    return image.convert('RGB')


def _grid(width: int, height: int, pixels: int = 1024 * 1024) -> tuple[int, int]:
    """The size a reference is given and an edit's canvas is: the picture's own when both sides are multiples of 16 and it
    is about what the model works at (0.5 to 1.1 megapixels); else its proportions at about `pixels`, sides rounded DOWN to
    16. The model's encoder crops each side down to a multiple of 16; a canvas rounded to the nearest 16 beside it made
    every edit that was not square drift by 16 px against its source (a 4:3 picture: reference 1168x880, canvas
    1184x880)."""
    # ... and each side is one the runner takes (256 to 2048: a 4096x256 strip is about a megapixel and on the grid, and
    # the runner refused it as the canvas; Codex on #75).
    if width % 16 == 0 and height % 16 == 0 and 0.5 * 1024 * 1024 <= width * height <= 1.1 * 1024 * 1024 and 256 <= min(width, height) and max(width, height) <= 2048:
        return width, height
    # One scale for both sides, so that the longer one fits the model's 2048: each side clamped on its own changed the
    # proportions of a long strip, and fitting it then cut its ends off (Codex on #75: 4000x400 lost a third of its width).
    scale = min((pixels / (width * height)) ** 0.5, 2048 / width, 2048 / height)
    return max(256, int(width * scale) // 16 * 16), max(256, int(height * scale) // 16 * 16)


def _placed(image: Image.Image, target: tuple[int, int]) -> Image.Image:
    """The whole picture at `target`. Where its proportions are the target's up to the grid (under 16 px of a side), it
    fills it, as the model's encoder would crop it; a picture too long or too tall for the model's sides is shown whole
    with a quiet band beside it (its own mean colour), never with its ends cut off."""
    scale = min(target[0] / image.width, target[1] / image.height)
    inside = image.width * scale, image.height * scale
    if target[0] - inside[0] < 16 and target[1] - inside[1] < 16:
        return ImageOps.fit(image, target, Image.LANCZOS, centering=(0.5, 0.5))
    return ImageOps.pad(image, target, Image.LANCZOS, color=image.resize((1, 1), Image.BOX).getpixel((0, 0)), centering=(0.5, 0.5))


def _reference(path: str, size: tuple[int, int] | None = None) -> dict:
    """A reference as the model is given it: as a person sees it (_seen), resized once (Lanczos) to exactly `size`, or to
    its own grid size, as PNG. The runner is told to keep that size: resizing it again there (it was resized here to 1.3
    megapixels, then there to 1.0) and cropping to 16 lost fine detail and the last pixels of each side."""
    file = Path(path).expanduser()
    if not file.is_file():
        raise store.missing(path, file)
    try:
        image = Image.open(file)
        image.load()
    except Exception:
        raise FigureError(f'{file.name} is not a picture that can be read.')
    image = _seen(image)
    target = size or _grid(image.width, image.height)
    if image.size != target:
        image = _placed(image, target)
    data = io.BytesIO()
    image.save(data, 'PNG')
    return {'name': file.stem + '.png', 'data': base64.b64encode(data.getvalue()).decode(), 'size': image.size}


def _fit(width: int, height: int, pixels: int = 1024 * 1024) -> tuple[int, int]:
    """The same proportions at about `pixels`, both sides multiples of 16."""
    scale = (pixels / (width * height)) ** 0.5
    return max(256, min(2048, round(width * scale / 16) * 16)), max(256, min(2048, round(height * scale / 16) * 16))


def generate(session: str, prompt: str, references: list[str] | None = None, size: str | None = None,
             width: int | None = None, height: int | None = None, seed: int | None = None, name: str | None = None) -> dict:
    prompt = (prompt or '').strip()
    if len(prompt) < 8:
        raise FigureError('prompt is too short: describe the whole picture (subject, setting, style, light, framing).')
    paths = list(references or [])
    if len(paths) > 4:
        raise FigureError('At most 4 reference pictures.')
    refs = [_reference(path) for path in paths]
    if width and height:
        width, height = round(width / 16) * 16, round(height / 16) * 16
    elif size:
        if size not in SIZES:
            raise FigureError(f'size must be one of {", ".join(SIZES)} (or give width and height).')
        width, height = SIZES[size]
    elif refs:
        # An edit keeps the picture it edits: its canvas is the very grid its first reference was given, so the result
        # lies on its source pixel for pixel.
        width, height = refs[0]['size']
    else:
        width, height = SIZES['square']
    job = {'prompt': prompt, 'width': width, 'height': height, 'seed': seed, 'steps': 16,
           # The references are already at the size the model takes them at: the runner keeps it (a runner that does not
           # know the word resizes them to one megapixel, as before).
           **({'reference_size': 'keep'} if refs else {}),
           'references': [{'name': ref['name'], 'data': ref['data']} for ref in refs]}
    answer = _remote(job)
    out = store.new_path(session, name, 'png', 'generated' if not refs else 'edited')
    store.write_atomic(out, base64.b64decode(answer['image']))
    facts = {key: answer.get(key) for key in ('seconds', 'seed', 'width', 'height', 'vram_peak_mib', 'others_mib', 'watts_mean', 'celsius_max', 'started_service')}
    store.record(session, out, 'generated' if not refs else 'edited', prompt=prompt, references=[str(path) for path in (references or [])] or None,
                 model='flux3-image-klein-int8', **facts)
    return {'path': str(out), 'references': [str(Path(path).expanduser().resolve()) for path in paths], **facts}


def check() -> dict:
    return _remote({'check': True})
