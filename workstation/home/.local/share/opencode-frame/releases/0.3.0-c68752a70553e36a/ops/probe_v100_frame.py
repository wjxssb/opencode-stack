#!/usr/bin/env python3
"""What the V100 worker gives the frame renderer, measured on the walk shot (evidence for P5): the worker's own
capabilities; anchors made from a clay frame by img2img at two strengths and by reference; a masked inpaint of the
holes left by carrying an anchor twelve frames on; one anchor at full size for the time and memory budget.

  <blender python> ops/probe_v100_frame.py PACKAGE OUT_DIR CONFIG.json
CONFIG: {"comfy": path, "comfy_args": [...], "prompt": "..."}
"""
import json
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender.imageio import write  # noqa: E402
from framerender.measures import edge_lift, geometry_edges  # noqa: E402
from framerender.package import Package  # noqa: E402
from framerender.propagate import Interval, fill  # noqa: E402
from framerender.reproject import Engine  # noqa: E402
from framerender.worker import ImageWorker  # noqa: E402


def grow(mask, r):
    out = mask.copy()
    for _ in range(r):
        p = np.pad(out, 1)
        out = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    return out


def main():
    package, out, config = sys.argv[1:4]
    cfg = json.load(open(config))
    os.makedirs(out, exist_ok=True)
    worker = ImageWorker(cfg['comfy'], cfg['comfy_args'], os.path.join(out, 'worker'))
    report = {'capabilities': None, 'anchors': [], 'inpaint': None, 'full_size': None}
    caps = worker.capabilities()
    report['capabilities'] = {k: caps.get(k) for k in ('tool_version', 'device', 'device_ok', 'operations', 'geometry_control', 'limits', 'policy', 'queue')}
    print('capabilities', json.dumps(report['capabilities']['operations']), flush=True)
    pkg = Package(package, scale=2)
    clay = pkg.clay(1)
    geo = geometry_edges(pkg, 1)
    write(os.path.join(out, 'clay-0001.png'), clay)
    prompt = cfg['prompt']
    best = None
    for how, denoise in (('img2img', 0.8), ('img2img', 0.65), ('reference', None)):
        t0 = time.time()
        (img, receipt), = worker.anchor(clay, prompt, how=how, denoise=denoise or 0.8, seed=20261109)
        name = f'anchor-{how}-{denoise}' if denoise else f'anchor-{how}'
        write(os.path.join(out, name + '.png'), img)
        row = {'how': how, 'denoise': denoise, 'size': list(img.shape[:2][::-1]), 'call_seconds': round(time.time() - t0, 1), 'receipt': receipt,
               'edges_loose': edge_lift(img, geo), 'edges_3px': edge_lift(img, geo, 3)}
        report['anchors'].append(row)
        print(name, row['call_seconds'], row['receipt']['vram_peak_mib'], row['edges_loose'], row['edges_3px'], flush=True)
        if how == 'img2img' and denoise == 0.8:
            best = img
    # the holes of frame 13 when anchor 1 is carried there alone, repaired under a mask
    eng = Engine(pkg)
    state = eng.chain(1, 0, list(range(2, 14)))[13]
    carried = eng.render(state, {0: (1, best)})
    hole = (state.conf < 0.4) | ~np.isfinite(carried[:, :, 0])
    base = fill(carried, ~hole, pkg.ids(13))
    mask = grow(hole, 3)
    write(os.path.join(out, 'inpaint-0013-before.png'), base)
    write(os.path.join(out, 'inpaint-0013-mask.png'), mask.astype('float32'))
    t0 = time.time()
    img, receipt = worker.edit(base, prompt, mask=mask, denoise=0.75, seed=7, purpose='region.inpaint')
    write(os.path.join(out, 'inpaint-0013-after.png'), img)
    change = np.abs(img - base).mean(axis=2)
    report['inpaint'] = {'frame': 13, 'hole_share': round(float(hole.mean()), 4), 'mask_share': round(float(mask.mean()), 4), 'call_seconds': round(time.time() - t0, 1),
                         'receipt': receipt, 'change_inside_mask': round(float(change[mask].mean()), 4), 'change_outside_mask': round(float(change[~mask].mean()), 4),
                         'edges_3px_before': edge_lift(base, geometry_edges(pkg, 13), 3), 'edges_3px_after': edge_lift(img, geometry_edges(pkg, 13), 3)}
    print('inpaint', json.dumps({k: v for k, v in report['inpaint'].items() if k != 'receipt'}), flush=True)
    # one anchor at the package's own size
    full = Package(package, scale=1)
    t0 = time.time()
    (img, receipt), = worker.anchor(full.clay(1), prompt, how='img2img', denoise=0.8, seed=20261109)
    write(os.path.join(out, 'anchor-img2img-0.8-1280.png'), img)
    report['full_size'] = {'size': [full.width, full.height], 'call_seconds': round(time.time() - t0, 1), 'receipt': receipt,
                           'edges_loose': edge_lift(img, geometry_edges(full, 1))}
    print('full', json.dumps({k: v for k, v in report['full_size'].items() if k != 'receipt'}), receipt['vram_peak_mib'], flush=True)
    json.dump(report, open(os.path.join(out, 'probe.json'), 'w'), indent=1, ensure_ascii=False)


main()
