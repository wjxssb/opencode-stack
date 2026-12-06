#!/usr/bin/env python3
"""Check a shot's frames and encode them on the CPU (P7).

  <blender python> ops/encode_shot.py WORKDIR [--out FILE.mp4] [--fps 24] [--crf 18] [--codec h264|h265] [--size WxH]
        [--post deflicker,denoise,interpolate=48] [--allow-duplicates] [--expect N]
  <blender python> ops/encode_shot.py --clay PACKAGE OUT_DIR [--scale 2] ...     the package's clay pictures as a video

The PNG sequence stays where it is. Post-processing is off unless --post names it; then FILE.mp4 is the unprocessed
video and FILE.post.mp4 the processed one. Exit 0 encoded and validated, 3 refused or failed.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender import encode as E  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('workdir')
    ap.add_argument('out_dir', nargs='?')
    ap.add_argument('--clay', action='store_true')
    ap.add_argument('--scale', type=int, default=2)
    ap.add_argument('--out')
    ap.add_argument('--fps', type=float, default=24)
    ap.add_argument('--crf', type=int, default=18)
    ap.add_argument('--codec', default='h264', choices=sorted(E.CODECS))
    ap.add_argument('--size')
    ap.add_argument('--post')
    ap.add_argument('--allow-duplicates', action='store_true')
    ap.add_argument('--expect', type=int)
    a = ap.parse_args()
    fps = int(a.fps) if float(a.fps).is_integer() else a.fps
    if a.clay:
        from framerender.imageio import write
        from framerender.package import Package
        if not a.out_dir:
            ap.error('--clay PACKAGE OUT_DIR')
        pkg = Package(a.workdir, scale=a.scale)
        root = os.path.join(a.out_dir, 'frames')
        os.makedirs(root, exist_ok=True)
        for i, f in enumerate(pkg.frames, start=1):
            write(os.path.join(root, f'frame_{i:06d}.png'), pkg.clay(f)[:, :, :3])
        out = a.out or os.path.join(a.out_dir, 'clay.mp4')
    else:
        root = os.path.join(a.workdir, 'frames')
        out = a.out or os.path.join(a.workdir, 'video.mp4')
    post = None
    if a.post:
        post = {}
        for part in a.post.split(','):
            name, _, value = part.partition('=')
            post[name] = int(value) if value.isdigit() else (value or True)
    size = tuple(int(v) for v in a.size.lower().split('x')) if a.size else None
    try:
        r = E.encode(root, out, fps=fps, crf=a.crf, codec=a.codec, size=size, post=post, allow_duplicates=a.allow_duplicates, expect=a.expect)
    except E.EncodeError as error:
        print('refused:', error, flush=True)
        return 3
    print(json.dumps({'video': r['video']['path'], 'bytes': r['video']['bytes'], 'seconds': r['video']['seconds'], 'probe': r['video']['probe'],
                      'frames': {k: r['frames'][k] for k in ('count', 'size', 'grey_frames', 'ok')}, 'post': r['post'] and r['post']['path'],
                      'record': r['record']}, indent=1), flush=True)
    return 0


sys.exit(main())
