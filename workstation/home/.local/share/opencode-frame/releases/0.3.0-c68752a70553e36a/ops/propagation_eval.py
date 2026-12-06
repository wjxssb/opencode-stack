#!/usr/bin/env python3
"""Propagation on a real shot with a known picture: the package's own clay render (evidence for P2/P4).

For each frame between two anchors: the clay of the anchors carried to it three ways, against its true clay.
  naive    the motion vectors alone, resampled frame after frame from the first anchor (no occlusion test, no mask):
           what plain optical-flow propagation does
  forward  the engine's chain from the first anchor alone
  both     the engine's chains from both anchors, fused (propagate.Interval)
The clay is lit by a light fixed to the view, so even a perfect carry differs a little where a surface turns.

  <blender python> ops/propagation_eval.py PACKAGE OUT_DIR --interval 25 37 [--interval 49 61] [--scale 2]
"""
import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender.imageio import write  # noqa: E402
from framerender.package import Package  # noqa: E402
from framerender.propagate import Interval  # noqa: E402
from framerender.reproject import Engine, HIGH, MEDIUM  # noqa: E402


def naive_step(img, flow):
    """Backward sampling of img at p + flow, bilinear, clamped at the border."""
    H, W = flow.shape[:2]
    gx, gy = np.meshgrid(np.arange(W), np.arange(H))
    x, y = np.clip(gx + flow[:, :, 0], 0, W - 1), np.clip(gy + flow[:, :, 1], 0, H - 1)
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    x1, y1 = np.minimum(x0 + 1, W - 1), np.minimum(y0 + 1, H - 1)
    fx, fy = (x - x0)[:, :, None], (y - y0)[:, :, None]
    return (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x1] * fx * (1 - fy) + img[y1, x0] * (1 - fx) * fy + img[y1, x1] * fx * fy).astype('float32')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('package')
    p.add_argument('out')
    p.add_argument('--interval', type=int, nargs=2, action='append', required=True)
    p.add_argument('--scale', type=int, default=2)
    a = p.parse_args()
    os.makedirs(a.out, exist_ok=True)
    pkg = Package(a.package, scale=a.scale, cache_frames=16)
    eng = Engine(pkg)
    report = []
    for A, B in a.interval:
        clayA, clayB = pkg.clay(A), pkg.clay(B)
        naive = clayA
        fwd = eng.start(A, 0)
        rows = []
        mid = (A + B) // 2

        def on_frame(m, r):
            nonlocal naive, fwd
            truth = pkg.clay(m)
            naive = naive_step(naive, pkg.flow(m, 'prev'))
            fwd = eng.step(fwd, m)
            fimg = eng.render(fwd, {0: (A, clayA)})
            err_naive = np.abs(naive - truth).mean(axis=2)
            f_ok = fwd.conf >= HIGH
            err_fwd = np.abs(np.nan_to_num(fimg) - truth).mean(axis=2)
            ok = ~r['hole']
            hi = r['conf'] >= HIGH
            err_both = np.abs(np.nan_to_num(r['image']) - truth).mean(axis=2)
            new = r['hole']           # what neither anchor reaches: the naive warp still paints something there
            rows.append({'frame': m,
                         'naive': {'mean_error_all': round(float(err_naive.mean()), 4), 'mean_error_where_no_history': round(float(err_naive[new].mean()), 4) if new.any() else None,
                                   'p99_error_all': round(float(np.percentile(err_naive, 99)), 4)},
                         'forward': {'high_share': round(float(f_ok.mean()), 4), 'mean_error_high': round(float(err_fwd[f_ok].mean()), 4),
                                     'p99_error_high': round(float(np.percentile(err_fwd[f_ok], 99)), 4)},
                         'both': {'high_share': r['stats']['high_share'], 'hole_share': r['stats']['hole_share'], 'disagree_share': r['stats']['disagree_share'],
                                  'mean_error_high': round(float(err_both[hi].mean()), 4), 'p99_error_high': round(float(np.percentile(err_both[hi], 99)), 4),
                                  'mean_error_medium': round(float(err_both[ok & ~hi].mean()), 4) if (ok & ~hi).any() else None}})
            if m == mid:
                shown = np.where(r['hole'][:, :, None], np.array([1.0, 0.0, 1.0], dtype='float32'), np.nan_to_num(r['image']))
                conf = np.repeat(r['conf'][:, :, None], 3, axis=2)
                panel = np.concatenate([np.concatenate([truth, naive], axis=1), np.concatenate([shown, conf], axis=1)], axis=0)
                write(os.path.join(a.out, f'panel-{A:04d}-{B:04d}-frame{m:04d}.png'), np.clip(panel, 0, 1))
        Interval(eng, A, B, clayA, clayB).run(on_frame=on_frame)
        summary = {k: {} for k in ('naive', 'forward', 'both')}
        for k in summary:
            for field in rows[0][k]:
                vals = [r[k][field] for r in rows if r[k][field] is not None]
                summary[k][field] = round(float(np.mean(vals)), 4) if vals else None
        report.append({'interval': [A, B], 'size': [pkg.width, pkg.height], 'frames': rows, 'mean_over_frames': summary})
        print(json.dumps({'interval': [A, B], 'mean_over_frames': summary}), flush=True)
    json.dump({'package': pkg.root, 'note': 'panel: true clay | naive warp / fused (holes magenta) | confidence', 'intervals': report},
              open(os.path.join(a.out, 'propagation-clay.json'), 'w'), indent=1)


main()
