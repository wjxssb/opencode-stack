#!/usr/bin/env python3
"""Verify a rendered shot against its geometry package (P6), or measure the package's own clay sequence.

  <blender python> ops/verify_shot.py PACKAGE WORKDIR [--scale 2] [--clay] [--thresholds FILE.json] [--label TEXT]
  <blender python> ops/verify_shot.py --baseline OUT.json --clean REPORT.json --generated REPORT.json [--noisy REPORT.json]

Without --clay: WORKDIR/frames/frame_NNNNNN.png, with the holes the renderer's ledger recorded; the report goes to
WORKDIR/verify/report.json. With --clay: the package's clay pictures as the sequence (consistent by construction: one
scene rendered frame by frame), to WORKDIR/verify-clay/report.json. Thresholds come from FILE.json, else from
framerender/baseline.json; without either the frames are measured and nothing is judged.

--baseline writes thresholds from reports: --clean a sequence known to be consistent (the clay sequence), --generated
frames each generated alone by the model (mode A: what its pictures reach against the geometry), --noisy a sequence
known not to be consistent in time (mode A again, unless another is given). The numbers and where they came from are
written with the thresholds. Exit 0 measured, 1 findings, 2 usage.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender import verify as V  # noqa: E402
from framerender.imageio import read  # noqa: E402
from framerender.package import Package  # noqa: E402
from framerender.render import Ledger  # noqa: E402
from framerender.reproject import Engine  # noqa: E402


class Shot:
    """What verify_sequence reads of a renderer, for a workdir that is already rendered."""

    def __init__(self, package, workdir, scale):
        self.pkg = Package(package, scale=scale, cache_frames=12)
        self.engine = Engine(self.pkg)
        self.dir = os.path.abspath(workdir)
        self.ledger = Ledger(self.dir) if os.path.exists(os.path.join(self.dir, 'ledger.jsonl')) else type('Empty', (), {'entries': {}})()
        self.log = lambda *m: print(*m, flush=True)


def baseline(a):
    def summary(path):
        body = json.load(open(path))
        return body['summary'], {'report': os.path.abspath(path), 'label': body.get('label'), 'package': body.get('package'), 'size': body.get('size'),
                                 'frames': len(body.get('frames') or [])}
    clean, clean_from = summary(a.clean)
    generated, generated_from = summary(a.generated)
    noisy, noisy_from = summary(a.noisy) if a.noisy else (generated, generated_from)
    T = V.thresholds_from(clean, noisy, generated)
    body = {'schema': 'opencode.frame-baseline/1', 'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'thresholds': T,
            'how': 'verify.thresholds_from: between the consistent sequence\'s worst frame and the inconsistent one\'s median for the checks over time; '
                   'from the generated frames\' own spread for the checks against the geometry',
            'from': {'clean': clean_from, 'noisy': noisy_from, 'generated': generated_from},
            'measured': {'clean': clean, 'noisy': noisy, 'generated': generated}}
    json.dump(body, open(a.baseline, 'w'), indent=1, ensure_ascii=False)
    print(json.dumps(T, indent=1))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('package', nargs='?')
    ap.add_argument('workdir', nargs='?')
    ap.add_argument('--scale', type=int, default=2)
    ap.add_argument('--clay', action='store_true')
    ap.add_argument('--thresholds')
    ap.add_argument('--label')
    ap.add_argument('--baseline')
    ap.add_argument('--clean')
    ap.add_argument('--generated')
    ap.add_argument('--noisy')
    a = ap.parse_args()
    if a.baseline:
        if not (a.clean and a.generated):
            ap.error('--baseline needs --clean and --generated')
        return baseline(a)
    if not (a.package and a.workdir):
        ap.error('PACKAGE and WORKDIR')
    T = None
    if a.thresholds:
        T = V.load_thresholds(a.thresholds)
    shot = Shot(a.package, a.workdir, a.scale)
    t0 = time.time()
    if a.clay:
        pictures = {f: shot.pkg.clay(f)[:, :, :3] for f in shot.pkg.frames}
        report = V.verify_pictures(shot.pkg, pictures, os.path.join(shot.dir, 'verify-clay'), T, shot.engine, label=a.label or 'the clay sequence', log=shot.log)
    else:
        root = os.path.join(shot.dir, 'frames')
        names = sorted(n for n in os.listdir(root) if n.startswith('frame_') and n.endswith('.png'))
        if len(names) != len(shot.pkg.frames):
            print(f'{len(names)} frames in {root}, the package has {len(shot.pkg.frames)}: verifying the first {min(len(names), len(shot.pkg.frames))}', flush=True)
        seq = {f: os.path.join(root, n) for f, n in zip(shot.pkg.frames, names)}
        report = V.verify_sequence(shot, seq, mode=a.label or '', thresholds=T)
    counts = report.get('counts')
    print(json.dumps({'report': report['path'], 'seconds': round(time.time() - t0, 1), 'counts': counts, 'note': report.get('note'),
                      'summary': report['summary']}, indent=1, default=str), flush=True)
    return 1 if counts and sum(counts.values()) else 0


sys.exit(main())
