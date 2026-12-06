#!/usr/bin/env python3
"""Plans for one shot: the adaptive planner at each preset and fixed intervals, side by side (evidence for P3).

  <blender python> ops/plan_shot.py PACKAGE OUT_DIR [--scale 2] [--fixed 6 8 12 24]
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender import planner  # noqa: E402
from framerender.package import Package  # noqa: E402
from framerender.reproject import Engine  # noqa: E402


def main():
    p = argparse.ArgumentParser()
    p.add_argument('package')
    p.add_argument('out')
    p.add_argument('--scale', type=int, default=2)
    p.add_argument('--fixed', type=int, nargs='*', default=[6, 8, 12, 24])
    p.add_argument('--presets', nargs='*', default=['fast', 'balanced', 'quality'])
    a = p.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rows = []
    for preset in a.presets:
        t0 = time.time()
        r = planner.plan(Package(a.package, scale=a.scale), preset)
        r['seconds'] = round(time.time() - t0, 1)
        json.dump(r, open(os.path.join(a.out, f'plan-{preset}.json'), 'w'), ensure_ascii=False, indent=1)
        rows.append((preset, r))
        print(preset, r['anchors'], r['cost'], r['seconds'], flush=True)
    engine = Engine(Package(a.package, scale=a.scale))
    for every in a.fixed:
        t0 = time.time()
        r = planner.fixed(None, every, engine=engine)
        r['seconds'] = round(time.time() - t0, 1)
        json.dump(r, open(os.path.join(a.out, f'plan-fixed-{every}.json'), 'w'), ensure_ascii=False, indent=1)
        rows.append((f'fixed-{every}', r))
        print(f'fixed-{every}', r['anchors'], r['cost'], r['seconds'], flush=True)
    lines = ['| plan | anchors | frames | min trusted | max without source | repair frames | hole area (frame-equivalents) | planning s |',
             '|---|---|---|---|---|---|---|---|']
    for name, r in rows:
        c = r['cost']
        lines.append(f"| {name} | {c['anchor_calls']} | {' '.join(map(str, r['anchors']))} | {c['min_high']:.1%} | {c['max_hole']:.2%} | "
                     f"{c['frames_with_holes']} | {c['hole_area_frames']:.3f} | {r['seconds']} |")
    open(os.path.join(a.out, 'plans.md'), 'w').write('\n'.join(lines) + '\n')
    print('\n'.join(lines))


main()
