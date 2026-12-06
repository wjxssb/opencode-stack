"""The finished frames checked and encoded (P7). The PNG sequence stays; the video is made from it on the CPU.

check_frames   frames/frame_000001.png ...: the count, the names without a gap, every file decoded in full, one size,
               three colour channels that are not all equal (a grey sequence is reported, not failed), no frame that is
               one flat value, no two frames with the same pixels (a list the caller may allow: a still shot repeats)
encode         FFmpeg libx264 (or libx265), CRF and frame rate as given, 4:2:0 BT.709, an even size; never a GPU
               encoder (the 5070 Ti hold the LLM, and NVENC would open a context on them)
probe          ffprobe on the result: codec, size, frame rate, the number of frames decoded, the duration; a full decode
               with errors fatal; three frames decoded back and compared with their PNG (a gross colour or order error
               shows as a PSNR under 20 dB; the encode itself measures over 30 at CRF 18)
post           denoise, deflicker and interpolation are OFF unless asked for. When asked, the unprocessed video is
               written first and kept, the processed one goes beside it as NAME.post.mp4 with its filters recorded.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time

import numpy as np

from .imageio import read

NAME = re.compile(r'^frame_(\d{6})\.png$')
CODECS = {'h264': 'libx264', 'h265': 'libx265'}
POST = {
    'denoise': lambda v: 'hqdn3d=' + (v if isinstance(v, str) else '1.5:1.5:4:4'),
    'deflicker': lambda v: 'deflicker=mode=pm:size=' + str(v if isinstance(v, int) and not isinstance(v, bool) else 5),
    'interpolate': lambda v: f'minterpolate=fps={int(v)}:mi_mode=mci:mc_mode=aobmc:vsbmc=1',
}
GROSS_PSNR = 20.0


class EncodeError(RuntimeError):
    pass


def check_frames(root, expect=None, allow_duplicates=False):
    """{'ok', 'count', 'size', 'problems': [...], ...} for a directory of frame_NNNNNN.png."""
    names = sorted(n for n in os.listdir(root) if NAME.match(n))
    others = sorted(n for n in os.listdir(root) if not NAME.match(n) and not n.startswith('.'))
    problems = []
    numbers = [int(NAME.match(n).group(1)) for n in names]
    if not names:
        problems.append({'check': 'count', 'detail': 'no frame_NNNNNN.png in the directory'})
    if expect is not None and len(names) != expect:
        problems.append({'check': 'count', 'detail': f'{len(names)} frames, {expect} expected'})
    gaps = sorted(set(range(1, (numbers[-1] if numbers else 0) + 1)) - set(numbers))
    if gaps:
        problems.append({'check': 'contiguous', 'detail': f'missing frame numbers {gaps[:20]}', 'frames': gaps})
    sizes, hashes, grey, rows = {}, {}, 0, []
    for name, n in zip(names, numbers):
        path = os.path.join(root, name)
        try:
            img = read(path)
        except Exception as error:  # a file cut short or not a picture: OpenImageIO refuses it
            problems.append({'check': 'readable', 'frame': n, 'detail': str(error)[:200]})
            continue
        if img.ndim != 3 or img.shape[2] < 3:
            problems.append({'check': 'colour', 'frame': n, 'detail': f'{img.shape[2] if img.ndim == 3 else 1} channel(s), 3 expected'})
            continue
        if not np.all(np.isfinite(img)):
            problems.append({'check': 'corrupt', 'frame': n, 'detail': 'values that are not finite'})
            continue
        rgb = img[:, :, :3]
        sizes.setdefault((img.shape[1], img.shape[0]), []).append(n)
        spread = float(rgb.max() - rgb.min())
        if spread < 2 / 255:
            problems.append({'check': 'corrupt', 'frame': n, 'detail': f'one flat value ({float(rgb.mean()):.3f})'})
        grey += bool(np.abs(rgb[:, :, 0] - rgb[:, :, 1]).max() < 1 / 255 and np.abs(rgb[:, :, 1] - rgb[:, :, 2]).max() < 1 / 255)
        hashes.setdefault(hashlib.sha256(np.rint(rgb * 255).astype('uint8').tobytes()).hexdigest(), []).append(n)
        rows.append(n)
    if len(sizes) > 1:
        common = max(sizes, key=lambda s: len(sizes[s]))
        odd = sorted(n for s, ns in sizes.items() if s != common for n in ns)
        problems.append({'check': 'size', 'detail': f'{len(odd)} frame(s) are not {common[0]}x{common[1]}', 'frames': odd[:50]})
    same = [ns for ns in hashes.values() if len(ns) > 1]
    if same and not allow_duplicates:
        problems.append({'check': 'duplicate', 'detail': f'{sum(len(ns) - 1 for ns in same)} frame(s) repeat the pixels of another', 'frames': same[:20]})
    size = max(sizes, key=lambda s: len(sizes[s])) if sizes else None
    return {'ok': not problems, 'root': os.path.abspath(root), 'count': len(names), 'decoded': len(rows), 'size': list(size) if size else None,
            'first': numbers[0] if numbers else None, 'last': numbers[-1] if numbers else None, 'grey_frames': grey,
            'duplicates': same, 'duplicates_allowed': bool(allow_duplicates), 'other_files': others[:20], 'problems': problems}


def _run(cmd, timeout=1800):
    env = {**os.environ, 'CUDA_VISIBLE_DEVICES': ''}
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if p.returncode != 0:
        raise EncodeError(f'{cmd[0]} exit {p.returncode}: {p.stderr.strip()[-600:]}')
    return p


def tools():
    out = {}
    for name in ('ffmpeg', 'ffprobe'):
        path = shutil.which(name)
        if not path:
            raise EncodeError(f'{name} is not installed')
        out[name] = {'path': path, 'version': _run([path, '-version']).stdout.splitlines()[0]}
    return out


def post_filters(post):
    """{'denoise': True, 'deflicker': 5, 'interpolate': 48} -> the filter chain, in a fixed order."""
    chain = []
    for name in ('denoise', 'deflicker', 'interpolate'):
        value = (post or {}).get(name)
        if value:
            chain.append(POST[name](value))
    unknown = sorted(set(post or {}) - set(POST))
    if unknown:
        raise EncodeError(f'post-processing {unknown} is not known; there is {sorted(POST)}')
    return chain


def encode(root, out, fps=24, crf=18, codec='h264', size=None, preset='medium', post=None, check=None, allow_duplicates=False, expect=None):
    """Encode root/frame_%06d.png to out (.mp4). Returns the record, also written beside the video as out + '.json'.
    Refuses a sequence that does not pass check_frames."""
    if codec not in CODECS:
        raise EncodeError(f'codec is one of {sorted(CODECS)}')
    checked = check or check_frames(root, expect=expect, allow_duplicates=allow_duplicates)
    if not checked['ok']:
        raise EncodeError('the frames do not pass: ' + '; '.join(f"{p['check']}: {p['detail']}" for p in checked['problems'][:5]))
    have = tools()
    w, h = size or checked['size']
    even = [w + w % 2, h + h % 2]
    scale = f'scale={even[0]}:{even[1]}:flags=lanczos:in_range=pc:out_range=tv:out_color_matrix=bt709'
    common = ['-c:v', CODECS[codec], '-preset', preset, '-crf', str(crf), '-pix_fmt', 'yuv420p', '-colorspace', 'bt709', '-color_primaries', 'bt709',
              '-color_trc', 'bt709', '-color_range', 'tv', '-movflags', '+faststart', '-an'] + (['-tag:v', 'hvc1'] if codec == 'h265' else [])
    source = ['-framerate', str(fps), '-start_number', str(checked['first']), '-i', os.path.join(root, 'frame_%06d.png')]
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    record = {'schema': 'opencode.frame-encode/1', 'frames': checked, 'fps': fps, 'crf': crf, 'codec': codec, 'encoder': CODECS[codec], 'device': 'cpu',
              'size': even, 'resized': even != list(checked['size']), 'tools': have, 'post': None}

    def make(path, filters, rate):
        tmp = path + '.part.mp4'
        cmd = [have['ffmpeg']['path'], '-hide_banner', '-loglevel', 'error', '-y', '-nostdin'] + source + ['-vf', ','.join(filters)] + common + [tmp]
        t0 = time.time()
        try:
            _run(cmd)
            got = probe(tmp, rate, even, root if rate == fps else None, checked['first'])
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        os.replace(tmp, path)
        return {'path': os.path.abspath(path), 'bytes': os.path.getsize(path), 'sha256': _sha(path), 'seconds': round(time.time() - t0, 2),
                'command': cmd[:-1] + [path], 'probe': got}

    record['video'] = make(out, [scale], fps)
    if record['video']['probe']['frames'] != checked['count']:
        raise EncodeError(f"{record['video']['probe']['frames']} frames in the video, {checked['count']} in the sequence")
    chain = post_filters(post)
    if chain:
        rate = int(post['interpolate']) if post.get('interpolate') else fps
        stem = out[:-4] if out.endswith('.mp4') else out
        record['post'] = {'asked': post, 'filters': chain, 'unprocessed': record['video']['path'], **make(stem + '.post.mp4', [scale] + chain, rate)}
    json.dump(record, open(out + '.json', 'w'), indent=1, ensure_ascii=False, default=str)
    record['record'] = os.path.abspath(out + '.json')
    return record


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def probe(path, fps, size, frames_root=None, first=1):
    """ffprobe and a full decode of a video; with frames_root, three frames decoded back against their PNG."""
    have = {n: shutil.which(n) for n in ('ffmpeg', 'ffprobe')}
    p = _run([have['ffprobe'], '-v', 'error', '-count_frames', '-select_streams', 'v:0', '-show_entries',
              'stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,nb_read_frames,color_space,color_range:format=duration,format_name,size',
              '-of', 'json', path])
    body = json.loads(p.stdout)
    if not body.get('streams'):
        raise EncodeError(f'{path} has no video stream')
    s, f = body['streams'][0], body['format']
    num, den = (int(x) for x in s['avg_frame_rate'].split('/'))
    got = {'codec': s['codec_name'], 'size': [s['width'], s['height']], 'pix_fmt': s['pix_fmt'], 'fps': round(num / max(den, 1), 4),
           'frames': int(s['nb_read_frames']), 'duration': round(float(f['duration']), 4), 'container': f['format_name'],
           'color_space': s.get('color_space'), 'color_range': s.get('color_range')}
    _run([have['ffmpeg'], '-v', 'error', '-xerror', '-nostdin', '-i', path, '-f', 'null', '-'])      # every frame decodes
    got['decodes'] = True
    wrong = []
    if got['size'] != list(size):
        wrong.append(f"size {got['size']}, {list(size)} asked")
    if abs(got['fps'] - fps) > 0.01:
        wrong.append(f"{got['fps']} fps, {fps} asked")
    if abs(got['duration'] - got['frames'] / fps) > 1.5 / fps:
        wrong.append(f"duration {got['duration']} s for {got['frames']} frames at {fps} fps")
    if frames_root:
        got['psnr'] = {}
        n = got['frames']
        for i in sorted({0, n // 2, n - 1}):
            raw = subprocess.run([have['ffmpeg'], '-v', 'error', '-nostdin', '-i', path, '-vf', f'select=eq(n\\,{i}),scale=in_color_matrix=bt709:out_range=pc',
                                  '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, timeout=300).stdout
            w, h = got['size']
            if len(raw) != w * h * 3:
                wrong.append(f'frame {i} decodes to {len(raw)} bytes')
                continue
            back = np.frombuffer(raw, dtype='uint8').reshape(h, w, 3).astype('float32') / 255
            png = read(os.path.join(frames_root, f'frame_{first + i:06d}.png'), 3)
            if png.shape != back.shape:
                continue                    # resized on the way: the size was checked above
            mse = float(((png - back) ** 2).mean())
            psnr = 99.0 if mse == 0 else round(float(10 * np.log10(1 / mse)), 2)
            got['psnr'][str(first + i)] = psnr
            if psnr < GROSS_PSNR:
                wrong.append(f'frame {first + i} comes back at {psnr} dB: the colours or the order are wrong')
    if wrong:
        raise EncodeError(f'{path}: ' + '; '.join(wrong))
    return got
