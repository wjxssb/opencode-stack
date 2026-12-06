#!/usr/bin/env python3
"""Render a shot with the FrameRenderer on the V100 worker and keep the evidence beside it.

  <blender python> ops/render_shot.py PACKAGE WORKDIR CONFIG.json [--mode A|B|C|D|E] [--scale 2] [--preset balanced]
        [--every 12] [--frames 1-72] [--no-verify] [--repair-rounds 1] [--no-model-repair] [--watch-gpus]
        [--no-memory] [--assets DIR] [--prefer-memory] [--inpaint-references] [--thresholds FILE.json]
        [--guide memory|scene|tint|clay] [--structure edges|depth] [--no-atlas] [--no-crops] [--look-candidates 4] [--reference-megapixels native|N]
CONFIG: {"comfy": path, "comfy_args": [...], "prompt": "...", "python": the interpreter the comfy tool runs with (default python3)}

Mode E generates every frame from its own animation frame, in order (--guide clay: without painting the clay with the
appearance memory; --no-crops: without the bank's character crops; --no-memory: neither, and nothing remembered).
--reference-megapixels (mode E): the size the model reads its reference pictures at; default the output's own size (the other
modes use the worker's 1 MP).

Mode D keeps a 3D appearance memory (--no-memory: without it, for comparison). --assets DIR: the appearance of the
shot's assets as earlier shots left it is read from DIR before the render and written there after it, so the next shot
of the same character or set starts from what this one accepted.

--watch-gpus samples this host's GPUs (the LLM's two 5070 Ti) every 10 s into WORKDIR/host-gpus.csv while the render
runs: the render must not change what they hold. The exit code is 0 done, 3 failed, 4 cancelled, 5 busy (another render
holds WORKDIR: nothing was started).
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender.render import Busy, Cancelled, FrameRenderer, RenderError  # noqa: E402
from framerender.worker import ImageWorker, WorkerError  # noqa: E402


def watch(path, stop, every=10):
    with open(path, 'a') as f:
        while not stop.is_set():
            try:
                out = subprocess.run(['nvidia-smi', '--query-gpu=index,name,memory.used,utilization.gpu', '--format=csv,noheader,nounits'],
                                     capture_output=True, text=True, timeout=20).stdout.strip().replace('\n', ' | ')
            except Exception as error:  # the watch is evidence, never a reason to stop a render
                out = f'error {error}'
            f.write(f'{time.strftime("%Y-%m-%dT%H:%M:%S%z")},{out}\n')
            f.flush()
            stop.wait(every)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('package')
    ap.add_argument('workdir')
    ap.add_argument('config')
    ap.add_argument('--mode', default='D', choices=['A', 'B', 'C', 'D', 'E'])
    ap.add_argument('--scale', type=int, default=2)
    ap.add_argument('--preset', default='balanced')
    ap.add_argument('--every', type=int, default=12)
    ap.add_argument('--frames')
    ap.add_argument('--seed', type=int, default=20261109)
    ap.add_argument('--candidates', type=int, default=2)
    ap.add_argument('--no-verify', action='store_true')
    ap.add_argument('--repair-rounds', type=int, default=1)
    ap.add_argument('--no-model-repair', action='store_true', help='mode D with holes filled on the CPU only')
    ap.add_argument('--watch-gpus', action='store_true')
    ap.add_argument('--no-memory', action='store_true', help='mode D without the appearance memory')
    ap.add_argument('--assets', help='a directory of asset appearance shared by the shots of the same assets')
    ap.add_argument('--prefer-memory', action='store_true', help='take the memory wherever it is more trusted than the carry, not only in holes')
    ap.add_argument('--inpaint-references', action='store_true', help='give the bank\'s crops to inpainting too')
    ap.add_argument('--thresholds', help='the verifier\'s thresholds (default framerender/baseline.json)')
    ap.add_argument('--guide', default='memory', choices=['memory', 'scene', 'tint', 'clay'],
                    help='mode E: picture 1 is the clay painted with the memory, with the memory but for the characters, or the clay alone')
    ap.add_argument('--structure', choices=['edges', 'depth'], help='mode E: the frame\'s geometry edges or depth map as one more reference picture (a hint; the worker has no depth or edge conditioning)')
    ap.add_argument('--no-atlas', action='store_true', help='mode E: paint the guide from kept pictures only, not from the atlas\'s cell colours')
    ap.add_argument('--no-crops', action='store_true', help='mode E without the bank\'s character crops as references')
    ap.add_argument('--look-candidates', type=int, default=4, help='mode E: candidates of the first frame, which sets the look')
    ap.add_argument('--reference-megapixels', help='native, or megapixels (default: native in mode E, the worker\'s own otherwise)')
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    os.makedirs(a.workdir, exist_ok=True)
    worker = ImageWorker(cfg['comfy'], cfg['comfy_args'], os.path.join(a.workdir, 'worker'), python=cfg.get('python', 'python3'))
    frames = None
    if a.frames:
        lo, hi = a.frames.split('-')
        frames = list(range(int(lo), int(hi) + 1))
    r = FrameRenderer(a.package, a.workdir, worker, cfg['prompt'], scale=a.scale, seed=a.seed, preset=a.preset, candidates=a.candidates,
                      fixed_every=a.every, frames=frames, log=lambda *m: print(*m, flush=True), memory=not a.no_memory, assets=a.assets,
                      prefer_memory=a.prefer_memory, inpaint_references=a.inpaint_references, guide=a.guide, guide_atlas=not a.no_atlas, structure=a.structure, look_candidates=a.look_candidates,
                      reference_crops=0 if a.no_crops else 3,
                      reference_megapixels=(a.reference_megapixels if a.reference_megapixels in (None, 'native') else float(a.reference_megapixels))
                      if a.reference_megapixels or a.mode != 'E' else 'native')
    if a.thresholds:
        from framerender import verify
        r.thresholds = verify.load_thresholds(a.thresholds)
    if a.no_model_repair:
        r.model_repair = False
    stop = threading.Event()
    if a.watch_gpus:
        threading.Thread(target=watch, args=(os.path.join(a.workdir, 'host-gpus.csv'), stop), daemon=True).start()
    try:
        body = r.render_sequence(a.mode, verify=not a.no_verify, repair_rounds=a.repair_rounds)
        print(json.dumps({k: body[k] for k in ('state', 'mode', 'frames', 'seconds', 'anchors', 'stats', 'cpu_seconds', 'max_rss_mib')}, default=str), flush=True)
        return 0
    except Busy as error:
        print('busy:', error, flush=True)
        return 5
    except Cancelled as error:
        print('cancelled:', error, flush=True)
        return 4
    except (RenderError, WorkerError) as error:
        print('failed:', error, flush=True)
        return 3
    finally:
        stop.set()


sys.exit(main())
