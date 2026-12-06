#!/usr/bin/env python3
"""Frame by frame from the animation, measured on the V100 worker (the user, 2026-11-09: "让动画动起来，以帧帧，然后再一帧帧
给生成然后最后合成视频"): what keeps a frame generated from its own clay frame on the animation's pose AND on the look
of the frames before it. Each way is run on a few frames, two of them consecutive, and scored: do its edges follow the
geometry (lift_3px, the character's outline), does the surface keep the look frame's colours (the appearance memory),
how much do two consecutive frames differ once the motion is taken out (flicker), seconds and VRAM.

  <blender python> ops/probe_frame_by_frame.py PACKAGE OUT_DIR CONFIG.json LOOK.png [--frames 13,14,37] [--baseline DIR]
CONFIG: {"comfy": path, "comfy_args": [...], "prompt": "..."}; LOOK.png: an accepted picture of frame 1.
--baseline DIR: frames/frame_NNNNNN.png of the shot generated from the clay alone at the worker's own reference size
(mode A), scored here beside the others without another model call.
"""
import argparse
import json
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender.appearance import Memory  # noqa: E402
from framerender.imageio import read, write  # noqa: E402
from framerender.measures import dilate, edge_lift, geometry_edges, picture_edges, silhouettes  # noqa: E402
from framerender.package import Package  # noqa: E402
from framerender.propagate import fill  # noqa: E402
from framerender.render import ROLES, with_roles  # noqa: E402
from framerender.reproject import Engine, MEDIUM  # noqa: E402
from framerender.verify import Verifier  # noqa: E402
from framerender.worker import ImageWorker  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('package')
    ap.add_argument('out')
    ap.add_argument('config')
    ap.add_argument('look')
    ap.add_argument('--frames', default='13,14,37')
    ap.add_argument('--baseline')
    ap.add_argument('--seed', type=int, default=20261109)
    ap.add_argument('--only', help='comma separated ways to run (default: all)')
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    os.makedirs(a.out, exist_ok=True)
    frames = [int(f) for f in a.frames.split(',')]
    pkg = Package(a.package, scale=2)
    native = round(pkg.width * pkg.height / 1e6, 3)
    worker = ImageWorker(cfg['comfy'], cfg['comfy_args'], os.path.join(a.out, 'worker'))
    engine = Engine(pkg)
    memory = Memory(pkg, root=os.path.join(a.out, 'appearance'))
    look = read(a.look, 3)[:pkg.height, :pkg.width]
    memory.add(1, look, path=a.look)
    characters = sorted(pkg.deforming)
    verifier = Verifier(pkg, engine)
    rows, pictures = [], {}

    def crops(f):
        return [r['path'] for r in memory.references(f, limit=1) if r['character']]

    def score(way, f, img, receipt=None, seconds=None, note=None):
        geo = geometry_edges(pkg, f)
        row = {'way': way, 'frame': f, 'lift_3px': edge_lift(img, geo, 3)['lift']}
        outlines = silhouettes(pkg, f, characters)
        if outlines:
            near = dilate(picture_edges(img), 3)
            row['silhouette'] = min(round(float((line & near).sum() / line.sum()), 4) for line in outlines.values())
        seen = {name: o for name, o in memory.compare(f, img).items() if 'palette' in o}
        for name, o in seen.items():
            if pkg.objects[name]['id'] in characters:
                row['character'] = {k: o[k] for k in ('palette', 'chroma', 'known')}
        px = sum(o['px'] for o in seen.values())
        if px:
            row['surface'] = {k: round(sum(o[k] * o['px'] for o in seen.values()) / px, 5) for k in ('palette', 'chroma')}
        before = pictures.get((way, f - 1))
        if before is not None:
            fl = verifier.measure({f - 1: before, f: img}, surface=False)['frames'][f].get('flicker') or {}
            row['flicker'] = {k: fl.get(k) for k in ('error', 'p95', 'block_max', 'uncompensated')}
        if receipt:
            row.update(seconds=receipt.get('seconds'), vram_peak_mib=receipt.get('vram_peak_mib'), call_seconds=seconds, seed=receipt.get('seed'),
                       sha256=receipt.get('sha256'))
        if note:
            row['note'] = note
        pictures[(way, f)] = img
        p = os.path.join(a.out, f'{way}-{f:04d}.png')
        write(p, img)
        row['path'] = p
        rows.append(row)
        print(json.dumps({k: v for k, v in row.items() if k not in ('path', 'sha256')}), flush=True)
        json.dump({'package': pkg.root, 'size': [pkg.width, pkg.height], 'native_megapixels': native, 'look': a.look, 'seed': a.seed,
                   'roles': ROLES, 'rows': rows}, open(os.path.join(a.out, 'probe.json'), 'w'), indent=1)
        return img

    def generate(way, f, references=(), roles=(), megapixels=native):
        t0 = time.time()
        prompt = with_roles(cfg['prompt'], roles)
        (img, receipt), = worker.anchor(pkg.clay(f), prompt, how='reference', references=references, seed=a.seed, megapixels=megapixels,
                                        key=f'probe-fbf-{way}-{f}-{a.seed}', purpose='frame.generate')
        return score(way, f, img, receipt, round(time.time() - t0, 1))

    only = set(a.only.split(',')) if a.only else None

    def wanted(way):
        return only is None or way in only

    for f in frames:
        write(os.path.join(a.out, f'clay-{f:04d}.png'), pkg.clay(f))
    if a.baseline:
        for f in frames:
            i = pkg.frames.index(f) + 1
            score('clay-1mp', f, read(os.path.join(a.baseline, 'frames', f'frame_{i:06d}.png'), 3), note='mode A, generated earlier: clay alone, references at 1 MP')
    if wanted('clay'):
        for f in frames:
            generate('clay', f)
    if wanted('look'):
        for f in frames:
            generate('look', f, [a.look], ['look'])
    if wanted('look-1mp'):
        generate('look-1mp', frames[0], [a.look], ['look'], megapixels=1.0)
    if wanted('crop'):
        for f in frames:
            generate('crop', f, crops(f), ['character'])
    if wanted('look+crop'):
        for f in frames:
            generate('look+crop', f, [a.look, *crops(f)], ['look', 'character'])
    # the frame before as a reference: each frame sees the one generated just before it, and the look frame
    if wanted('chain') and ('look', frames[0]) in pictures:
        f0 = frames[0]
        pictures[('chain', f0)] = pictures[('look', f0)]
        last = os.path.join(a.out, f'look-{f0:04d}.png')
        for f in range(f0 + 1, f0 + 4):
            write(os.path.join(a.out, f'clay-{f:04d}.png'), pkg.clay(f))
            generate('chain', f, [last, a.look], ['previous', 'look'])
            last = os.path.join(a.out, f'chain-{f:04d}.png')
    # the frame before carried one frame on by the geometry, as a reference (the same picture, already moved)
    if wanted('carried') and ('look', frames[0]) in pictures:
        f0 = frames[0]
        pictures[('carried', f0)] = pictures[('look', f0)]
        for f in range(f0 + 1, f0 + 4):
            state = engine.step(engine.start(f - 1, 0), f)
            moved = engine.render(state, {0: (f - 1, pictures[('carried', f - 1)])})
            ok = (state.conf >= MEDIUM) & np.isfinite(moved[:, :, 0])
            base = fill(np.nan_to_num(moved), ok, pkg.ids(f))
            p = os.path.join(a.out, f'carried-in-{f:04d}.png')
            write(p, base)
            generate('carried', f, [p, a.look], ['carried', 'look'])
    print('done', flush=True)


main()
