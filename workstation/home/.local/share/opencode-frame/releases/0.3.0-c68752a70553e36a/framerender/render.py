"""FrameRenderer v2: Geometry-Aware Temporal Rendering (2026-11-09, the user: "让 OpenCode 使用现有 Blender Geometry
Package 和 V100 Image Worker，生成高质量、时间连续的视频，而不依赖大型视频扩散模型").

A shot's frames from its Geometry Package and a few generated pictures. render_sequence(mode):
  A  independent: every frame generated from its clay picture (reference mode), one prompt, one seed. The baseline of
     cost and of flicker.
  B  fixed keyframes + propagation: anchors every N frames, each generated from its clay (the first anchor as a style
     reference); the frames between carried from both anchors by the geometry; what neither reaches filled on the CPU.
     No model on the frames between.
  C  geometry-aware img2img, frame by frame: each frame is the previous output carried one frame on; the model repaints,
     under a mask, what that carry does not trust (holes and medium trust). A model call on most frames.
  D  hybrid adaptive, the default: anchors where the planner puts them; the first generated, each next one the previous
     carried to it with its holes inpainted (a keyframe update; generated afresh when most of it is new); the frames
     between from both anchors; a region neither anchor reaches repaired once (the model if it is more than a sliver,
     else the CPU) and carried on; then the temporal verifier, and the frames it flags repaired again where it points,
     a bounded number of times. A frame with nothing to repair is carried as it is: no model call.

The model never sees depth or normals (the worker's capabilities: no ControlNet for Klein here); the geometry constrains
the result by preprocessing — reprojection, masks, clay references — and reports say so.

  E  frame by frame from the animation (the user, 2026-11-09: "让动画动起来，以帧帧，然后再一帧帧给生成然后最后合成视频"):
     the animation moves first; every frame is then generated from its own animation frame, in shot order, and the
     frames are joined into the video. What holds the look together is the appearance memory, not carried pixels: the
     picture the model gets for frame f is f's clay frame already painted with what the memory holds of the surfaces
     f shows (the guide), so the pose comes from the animation and the look from what was accepted before; what the
     model adds on surfaces not seen yet is remembered for the frames after. Measured on the walk before this mode
     was written: a whole earlier picture given as a second reference makes the model copy that picture's pose
     (lift_3px 0.03-0.06 against 0.46-0.50 for the clay alone), whatever the prompt says about roles; so the look has
     to be in picture 1. One model call per frame, references read at the output's own size (15 s and 8.6 GB a frame
     at 640x368 against 44 s and 13.9 GB at the worker's 1 MP).

Mode D keeps a 3D appearance memory (appearance.Memory): every accepted picture is remembered on the surface it shows,
in the package's canonical coordinates. A surface that was seen, hidden and comes back (a character turns, an arm
passes, the camera goes round) is taken from the memory instead of being painted again; a new anchor is generated with
the Reference Bank's crops of the objects it shows, from the nearest direction they were seen from, and is chosen among
its candidates by how its edges follow the geometry (a gate measured on generated frames; one more batch when no
candidate passes, then the best is kept and the miss recorded) and by how it agrees with what the memory holds.
Anchors and the intervals between them are made in shot order, so each step sees what the steps before it accepted.

Every step is a line in ledger.jsonl with a key made of everything it depends on: the package's content, the frames,
prompt, seed, the anchors' hashes, the settings, the renderer's version. A step whose key is done and whose files still
have their hashes is not done again (resume); a changed anchor changes the keys of the two intervals beside it and of
nothing else. V100 jobs carry idempotency keys made from the step key, so a resumed render replays a job rather than
submitting it twice. A failed job is tried again at most `max_tries` times with a new key, then the render stops with
status failed and the step that failed; a signal cancels the job running on the V100 and stops with status cancelled.
"""
import fcntl
import hashlib
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import time

import numpy as np

from . import planner
from .appearance import Memory, direction_bin
from .imageio import read, write
from .measures import edge_lift, geometry_edges, picture_edges, silhouettes
from .package import Package
from .propagate import Interval, fill
from .reproject import Engine, HIGH, MEDIUM
from .store import Store
from .worker import WorkerError, sha256_file

VERSION = 'frame-0.3.0'
MODES = ('A', 'B', 'C', 'D', 'E')

# What each picture given to the model is for, said in the prompt. Without it the model takes a reference's pose and
# framing instead of the clay's (measured on the walk: mode B's anchors, given the first anchor as a reference, all
# stood as the first one did: lift_3px 0.04 where the clay alone gives 0.33).
ROLES = {
    'look': 'shows how the characters and the set look: clothes, hair, faces, materials, colours and light. Take only the look from it; '
            'ignore its poses, positions and framing',
    'character': 'is a crop of the character from another moment: the same person, clothes and colours. Take only the look from it; ignore its pose and size',
    'previous': 'is the frame just before this one in the same shot: everything must look the same as in it; only the pose and positions '
                'move on, as the clay render shows',
    'carried': 'is the frame just before this one, already moved to where things are now: keep its look exactly wherever it is sharp; its '
               'smeared or blurred parts are places it could not see',
    # the Geometry Package's own structure, as a picture. The worker's model has no depth or edge conditioning (no
    # ControlNet): this is a reference image with a sentence, a hint the model may follow, measured like any other
    'edges': "is a line drawing of this exact frame, traced from its 3D scene: the outlines of every figure and object as they must be. "
             "The result's outlines lie on these lines; take no colour or style from it",
    'depth': 'is the depth map of this exact frame from its 3D scene (near is bright, far is dark): keep every surface at this distance '
             'and every figure exactly this shape and pose; take no colour or style from it',
}


def structure_picture(pkg, f, kind):
    """The frame's geometry as a picture the image model can be shown: 'edges' (outlines, depth steps and creases, white
    on black) or 'depth' (near bright, far dark, by rank so the whole range is used)."""
    if kind == 'edges':
        return np.repeat(grow(geometry_edges(pkg, f), 1)[:, :, None], 3, axis=2).astype('float32')
    z = pkg.depth(f)
    hit = np.isfinite(z)
    out = np.zeros(z.shape, dtype='float32')
    if hit.any():
        near = 1.0 / np.maximum(z[hit], 1e-6)
        order = np.argsort(np.argsort(near, kind='stable'), kind='stable')
        out[hit] = 0.1 + 0.9 * order / max(len(order) - 1, 1)
    return np.repeat(out[:, :, None], 3, axis=2)


PAINTED = ("Image 1 is this exact frame, partly finished. Its photographic parts are final: keep their colours, textures, clothes and light as they "
           "are. Its plain grey clay parts are unfinished: render them as the same photograph, matching the finished parts. Keep the camera, the "
           "layout, the proportions and every figure's pose, position and size exactly as image 1 has them.")


TINT = 32                   # the atlas level a character is tinted from in the guide (appearance.PALETTE: garments, not texture)
TINTED = ("The mannequin in image 1 is the character, unfinished, coloured only roughly as its clothes, skin and hair are: render the person "
          "in exactly the mannequin's pose, limb for limb, at the same position and size, each part in the colour it has there.")
MANNEQUIN = ("The grey mannequin in image 1 is the character, unfinished: render the person in exactly the mannequin's pose, limb for limb, "
             "at the same position and size.")


def with_roles(prompt, roles, painted=False, mannequin=False):
    """The prompt with the role of every picture the model gets: picture 1 is always the frame's clay (painted: with
    what the appearance memory holds of it; mannequin: its characters left as clay)."""
    if not roles and not painted:
        return prompt
    lines = [PAINTED + (' ' + {True: MANNEQUIN, 'tint': TINTED}[mannequin] if mannequin else '') if painted else
             "Image 1 is a clay render of this exact frame: keep its camera, the layout, the proportions and every figure's pose, position and size exactly."]
    lines += [f'Image {i} {ROLES[role]}.' for i, role in enumerate(roles, start=2)]
    return ' '.join(lines) + ' ' + prompt


class RenderError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


class Busy(RenderError):
    """Another render holds this working directory: nothing was started and nothing of the other render was touched."""


def shortfall(candidate):
    """How far below the gate a candidate is where it is furthest below, as a share of the threshold (0: it passes)."""
    return max((miss(m) for m in candidate.get('missed') or ()), default=0.0)


def miss(missed):
    """One missed check (metric, value, threshold): how far below, as a share of the threshold."""
    _, value, threshold = missed
    return (threshold - value) / abs(threshold) if threshold else threshold - value


def keyof(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:20]


def grow(mask, r):
    out = mask.copy()
    for _ in range(int(r)):
        p = np.pad(out, 1)
        out = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    return out


def erode(mask, r):
    return ~grow(~mask, r)


def feather(mask, r=3):
    """A soft edge for compositing: 1 inside the mask fading to 0 over r pixels outside it."""
    alpha = mask.astype('float32')
    for i in range(1, int(r) + 1):
        ring = grow(mask, i) & (alpha == 0)
        alpha[ring] = 1 - i / (r + 1)
    return alpha


def blocks(mask, size=8):
    """Connected groups of size x size blocks holding any of mask: the regions a report counts."""
    H, W = mask.shape
    h, w = (H + size - 1) // size, (W + size - 1) // size
    grid = np.zeros((h, w), dtype=bool)
    ys, xs = np.nonzero(mask)
    grid[ys // size, xs // size] = True
    seen = np.zeros_like(grid)
    regions = []
    for y, x in zip(*np.nonzero(grid)):
        if seen[y, x]:
            continue
        stack, cells = [(y, x)], []
        seen[y, x] = True
        while stack:
            cy, cx = stack.pop()
            cells.append((cy, cx))
            for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                if 0 <= ny < h and 0 <= nx < w and grid[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        cy, cx = zip(*cells)
        regions.append({'box': [int(min(cx)) * size, int(min(cy)) * size, int(max(cx) + 1) * size, int(max(cy) + 1) * size], 'blocks': len(cells)})
    return regions


class Ledger:
    """Done steps by key, with their files' hashes; appended and synced line by line."""

    def __init__(self, root):
        self.path = os.path.join(root, 'ledger.jsonl')
        self.entries = {}
        if os.path.exists(self.path):
            for line in open(self.path):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue            # a line cut by a crash: the step is simply not done
                self.entries[e['key']] = e

    def valid(self, key):
        e = self.entries.get(key)
        if not e or e.get('status') != 'done':
            return None
        for f in e.get('files', []):
            if not os.path.exists(f['path']) or sha256_file(f['path']) != f['sha256']:
                return None
        return e

    def put(self, key, **fields):
        e = {'key': key, 'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), **fields}
        with open(self.path, 'a') as f:
            f.write(json.dumps(e, ensure_ascii=False, default=str) + '\n')
            f.flush()
            os.fsync(f.fileno())
        self.entries[key] = e
        return e


def files(*paths):
    return [{'path': p, 'sha256': sha256_file(p)} for p in paths]


def mask_of(path):
    m = read(path, 1)
    return (m[:, :, 0] if m.ndim == 3 else m) > 0.5


def code_version():
    """The commit of the code that is running and whether it differs from it: a render's record names what made it."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        run = lambda *a: subprocess.run(['git', '-C', here, *a], capture_output=True, text=True, timeout=20).stdout.strip()
        return {'commit': run('rev-parse', '--short=12', 'HEAD') or None, 'dirty': bool(run('status', '--porcelain', '--', '.'))}
    except (OSError, subprocess.SubprocessError):
        return {'commit': None, 'dirty': None}


class FrameRenderer:
    def __init__(self, package, workdir, worker, prompt, scale=2, seed=20261109, preset='balanced', candidates=2, max_tries=2,
                 fixed_every=12, plan_scale=None, fresh_above=0.35, thick=2, repair_share=0.0005, inpaint_denoise=0.75,
                 refine_denoise=0.6, log=print, frames=None, memory=True, assets=None, prefer_memory=False, reference_crops=3,
                 inpaint_references=False, gate_rounds=1, guide='memory', guide_atlas=True, look_candidates=4, structure=None, reference_megapixels='native', **floors):
        self.pkg = Package(package, scale=scale, cache_frames=12)
        self.engine = Engine(self.pkg)
        self.frames = list(frames or self.pkg.frames)
        self.dir = os.path.abspath(workdir)
        os.makedirs(self.dir, exist_ok=True)
        self.ledger = Ledger(self.dir)
        self.worker, self.prompt, self.seed, self.preset = worker, prompt, int(seed), preset
        self.candidates, self.max_tries, self.fixed_every = int(candidates), int(max_tries), int(fixed_every)
        self.plan_scale = plan_scale if plan_scale is not None else max(1, self.pkg.full_width // 640)
        self.fresh_above, self.thick, self.repair_share = fresh_above, int(thick), repair_share
        self.inpaint_denoise, self.refine_denoise = inpaint_denoise, refine_denoise
        self.floors = floors
        self.thresholds = None        # the verifier's; None reads framerender/baseline.json (without one it only measures)
        # mode D's appearance memory (made when the render starts); assets: a directory shared by the shots of the same
        # assets, read before the render (what earlier shots kept) and written after it
        self.use_memory, self.assets, self.prefer_memory = bool(memory), assets, bool(prefer_memory)
        self.reference_crops, self.inpaint_references, self.gate_rounds = int(reference_crops), bool(inpaint_references), int(gate_rounds)
        self.memory, self.gate = None, None
        # mode E: what picture 1 is ('memory': the clay painted with the appearance memory; 'clay': the clay alone, the
        # comparison's row without the memory), how many candidates the first frame has (it sets the look), and the size
        # references are read at ('native': the output's own; None: the worker's 1 MP)
        self.guide_from, self.guide_atlas, self.look_candidates = guide, bool(guide_atlas), int(look_candidates)
        if structure not in (None, 'edges', 'depth'):
            raise ValueError('structure is edges, depth or None')
        self.structure = structure        # mode E: the frame's edges or depth as one more reference picture
        self.megapixels = round(self.pkg.width * self.pkg.height / 1e6, 3) if reference_megapixels == 'native' else reference_megapixels
        self.code = code_version()
        self.model_repair = True      # mode D: False leaves every hole to the CPU fill (the comparison's 'without repair' row)
        self.log = log or (lambda *a, **k: None)
        sha = hashlib.sha256()
        for name in ('manifest.json', 'cameras.json', 'animation.json', 'scene_graph.json'):
            sha.update(open(os.path.join(self.pkg.root, name), 'rb').read())
        self.package_sha = sha.hexdigest()
        self.base = {'renderer': VERSION, 'package': self.package_sha, 'scale': scale, 'prompt': hashlib.sha256(prompt.encode()).hexdigest()}
        self.stats = {'v100_runs': 0, 'v100_replayed': 0, 'v100_seconds': 0.0, 'vram_peak_mib': None, 'anchors_generated': 0,
                      'anchors_updated': 0, 'model_repairs': 0, 'repair_regions': 0, 'cpu_fills': 0, 'retries': 0, 'steps_reused': 0,
                      'frames_reused_as_carried': 0, 'memory_fill_px': 0, 'gate_misses': 0, 'frames_generated': 0, 'frames_retried': 0,
                      'stage_seconds': {}}
        self.status_path = os.path.join(self.dir, 'status.json')

    # ---- bookkeeping ---------------------------------------------------------------------------------------------------
    def settings(self):
        """What this render was asked for and what makes its pictures, for the shot's record."""
        describe = getattr(self.worker, 'describe', None)
        return {'seed': self.seed, 'preset': self.preset, 'frames': [self.frames[0], self.frames[-1], len(self.frames)], 'guide': self.guide_from,
                'guide_atlas': self.guide_atlas, 'structure': self.structure, 'look_candidates': self.look_candidates, 'reference_crops': self.reference_crops,
                'reference_megapixels': self.megapixels, 'gate': self.gate, 'gate_rounds': self.gate_rounds, 'memory': self.use_memory, 'assets': self.assets,
                'prompt_sha256': self.base['prompt'], 'worker': describe() if describe else {'kind': type(self.worker).__name__}}

    def status(self, state, **extra):
        if state == 'running':
            self.running = extra = {**getattr(self, 'running', {}), **extra}
        usage = resource.getrusage(resource.RUSAGE_SELF)
        body = {'state': state, 'renderer': VERSION, 'code': self.code, 'pid': os.getpid(), 'pid_file': os.environ.get('FRAME_PID_FILE'), 'package': self.pkg.root, 'size': [self.pkg.width, self.pkg.height], 'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                'settings': self.settings(), 'command': sys.argv,
                'stats': self.stats, 'cpu_seconds': round(usage.ru_utime + usage.ru_stime, 1), 'max_rss_mib': usage.ru_maxrss // 1024, **extra}
        tmp = self.status_path + '.tmp'
        json.dump(body, open(tmp, 'w'), indent=1, default=str)
        os.replace(tmp, self.status_path)
        return body

    def progress(self, stage, done, of):
        self.status('running', progress={'stage': stage, 'done': done, 'of': of})

    def version(self, key):
        """A done step as the steps after it see it: its key and the hash of what it made. A step made again with other
        content (a retry, another worker) so invalidates everything computed from it."""
        return f"{key}:{self.ledger.entries[key]['files'][0]['sha256'][:16]}"

    def path(self, *parts):
        p = os.path.join(self.dir, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        return p

    def _count(self, receipt):
        if receipt.get('replayed'):
            self.stats['v100_replayed'] += 1
        else:
            self.stats['v100_runs'] += 1
            self.stats['v100_seconds'] += float(receipt.get('seconds') or 0)
        peak = receipt.get('vram_peak_mib')
        if peak is not None:
            self.stats['vram_peak_mib'] = max(self.stats['vram_peak_mib'] or 0, peak)

    def _model(self, what, key, fn):
        """A V100 job with bounded tries: a failure is tried again with a new key (the same key would replay it)."""
        last = None
        for attempt in range(self.max_tries):
            k = key if attempt == 0 else f'{key}-try{attempt + 1}'
            try:
                return fn(k)
            except WorkerError as error:
                if self.worker.stopping:
                    raise Cancelled(str(error))
                last = error
                self.stats['retries'] += 1
                self.log(f'{what}: attempt {attempt + 1} failed: {error}')
        raise RenderError(f'{what} failed {self.max_tries} times: {last}')

    # ---- anchors ---------------------------------------------------------------------------------------------------------
    def plan(self):
        settings = {'preset': self.preset, **self.floors}
        key = keyof(self.base, 'plan', planner.settings(self.preset, **self.floors), self.plan_scale, self.frames)
        done = self.ledger.valid(key)
        if done:
            self.stats['steps_reused'] += 1
            return json.load(open(done['files'][0]['path']))
        t0 = time.time()
        r = planner.plan(Package(self.pkg.root, scale=self.plan_scale), self.preset, **self.floors)
        r['seconds'] = round(time.time() - t0, 1)
        p = self.path('plan.json')
        json.dump(r, open(p, 'w'), indent=1, ensure_ascii=False)
        self.ledger.put(key, step='plan', status='done', files=files(p), anchors=r['anchors'])
        return r

    def remember(self, f, key, mask=None, source='anchor', path=None, keep=True, bank=True):
        """An accepted picture into the appearance memory, as its file holds it (so a resumed render remembers the same)."""
        if self.memory is None:
            return None
        e = self.ledger.entries.get(key) or {}
        path = path or e['files'][0]['path']
        # what made the picture: the ledger's row of the step and the worker's receipt of the run, where the step had one
        chosen = (e.get('candidates') or [{}])[e.get('chosen') or 0] if e.get('candidates') else {}
        receipt = e.get('receipt') or chosen.get('receipt') or {}
        made = {'ledger': self.ledger.path, 'key': key, 'step': e.get('step'), 'seed': e.get('seed', receipt.get('seed')),
                'receipt': {k: receipt[k] for k in ('graph', 'run', 'sha256', 'replayed') if k in receipt} or None}
        return self.memory.add(f, read(path, 3), mask=mask, source=source, key=key, path=path, sha256=sha256_file(path), keep=keep, bank=bank, provenance=made)

    def remember_anchor(self, f, key):
        e = self.ledger.entries[key]
        new = e.get('new_mask')            # an updated anchor: only what the model made is new; the rest came from views the memory has
        self.remember(f, key, mask=mask_of(new) if new else None)

    def references(self, f, style=None):
        """Reference pictures for generating frame f: the style anchor, then the bank's crops of the objects in it."""
        rows = self.memory.references(f, limit=self.reference_crops) if self.memory is not None else []
        return ([style] if style else []) + [r['path'] for r in rows], rows

    def score(self, f, img, geo, outlines):
        row = {'lift_3px': edge_lift(img, geo, 3)['lift'], 'lift': edge_lift(img, geo)['lift']}
        if outlines:
            near = grow(picture_edges(img), 3)
            row['silhouette'] = {name: round(float((line & near).sum() / line.sum()), 4) for name, line in outlines.items()}
        if self.memory is not None and (self.memory.records or self.memory.primed):
            seen = [o for o in self.memory.compare(f, img).values() if 'palette' in o]
            px = sum(o['px'] for o in seen)
            if px >= 0.1 * img.shape[0] * img.shape[1]:
                row['memory'] = {'palette': round(sum(o['palette'] * o['px'] for o in seen) / px, 5),
                                 'chroma': round(sum(o['chroma'] * o['px'] for o in seen) / px, 5), 'px': px}
        return row

    def passes(self, row):
        """The geometry gate, measured on frames generated alone (baseline.json): [(metric, value, threshold)] it misses."""
        gate, missed = self.gate or {}, []
        if gate.get('lift_3px') is not None and row['lift_3px'] < gate['lift_3px']:
            missed.append(('lift_3px', row['lift_3px'], gate['lift_3px']))
        if gate.get('silhouette') is not None and row.get('silhouette'):
            name, value = min(row['silhouette'].items(), key=lambda kv: kv[1])
            if value < gate['silhouette']:
                missed.append((f'silhouette:{name}', value, gate['silhouette']))
        return missed

    def pick(self, scored):
        """The candidate kept: among those through the gate, the one that agrees best with the appearance memory where
        the memory knows the surface, else the one whose edges line up best. None through: the one nearest to passing on
        the check it misses by most (the highest lift_3px alone once kept a picture whose character stood elsewhere:
        silhouette 0.49, against a candidate at 0.67 that missed lift_3px by 0.0002). Returns (candidate, by memory)."""
        through = [c for c in scored if not c['missed']]
        pool = through or scored
        by_memory = bool(through) and len(pool) > 1 and all('memory' in c for c in pool)
        if by_memory:
            return min(pool, key=lambda c: c['memory']['palette']), True
        if through or not self.gate:
            return max(pool, key=lambda c: c['lift_3px']), False
        return min(pool, key=shortfall), False

    def anchor_fresh(self, f, style=None, seed=None, candidates=None, step='anchor.generate'):
        """anchor.generate: frame f from its clay picture by reference (with the style anchor and the bank's crops of
        the objects it shows), several seeds. Kept: among the candidates whose edges follow the geometry (the gate), the
        one that agrees best with the appearance memory where the memory knows the surface, else the one whose edges
        line up best. No candidate through the gate: one more batch with other seeds (gate_rounds), then the best is
        kept and the miss is recorded. Returns (picture, key)."""
        seed = self.seed + 10 * f if seed is None else seed
        n = self.candidates if candidates is None else candidates
        refs, ref_rows = self.references(f, style) if step != 'frame.generate' else (([style] if style else []), [])
        ref_shas = [sha256_file(p) for p in refs]
        key = keyof(self.base, step, f, seed, n, ref_shas, self.gate, self.gate_rounds, self.memory.version() if self.memory is not None else None)
        done = self.ledger.valid(key)
        if done:
            self.stats['steps_reused'] += 1
            return read(done['files'][0]['path'], 3), key
        clay = self.pkg.clay(f)
        geo = geometry_edges(self.pkg, f)
        outlines = silhouettes(self.pkg, f, sorted(self.pkg.deforming))
        scored, rounds = [], 0
        while True:
            k, sd = (key, seed) if rounds == 0 else (f'{key}-gate{rounds}', seed + 7919 * rounds)
            got = self._model(f'{step} {f}', k, lambda kk: self.worker.anchor(clay, self.prompt, how='reference', references=refs, seed=sd, count=n, key=kk))
            for img, receipt in got:
                self._count(receipt)
                scored.append({**self.score(f, img, geo, outlines), 'batch': rounds, 'receipt': receipt, 'img': img})
            for c in scored:
                c['missed'] = self.passes(c)
            through = [c for c in scored if not c['missed']]
            if through or not self.gate or rounds >= self.gate_rounds or step == 'frame.generate':
                break
            rounds += 1
            self.log(f'{step} {f}: no candidate follows the geometry ({scored[-1]["missed"]}); one more batch')
        best, by_memory = self.pick(scored)
        rejected = []
        for c in scored:
            if c is best:
                continue
            metric, value, threshold = c['missed'][0] if c['missed'] else (('memory.palette', c['memory']['palette'], best['memory']['palette']) if by_memory
                                                                      else ('lift_3px', c['lift_3px'], best['lift_3px']))
            reason = 'does not follow the geometry (below the gate)' if c['missed'] else \
                'the kept candidate agrees better with the appearance memory' if by_memory else 'the kept candidate follows the geometry better'
            kept = self.path('anchors', 'rejected', f'{f:04d}-{key}-{scored.index(c)}.png')      # the picture stays with its reason
            write(kept, c['img'])
            rejected.append({'run': c['receipt'].get('run'), 'path': kept, 'seed': c['receipt'].get('seed'), 'metric': metric,
                             'value': value, 'threshold': threshold, 'reason': reason})
        finding = None
        if self.gate and not through and step != 'frame.generate':
            metric, value, threshold = best['missed'][0]
            finding = {'kind': 'GEOMETRY_MISMATCH', 'metric': metric, 'value': value, 'threshold': threshold,
                       'detail': f'no candidate of {len(scored)} in {rounds + 1} batches follows the geometry; the best was kept'}
            self.stats['gate_misses'] += 1
        p = self.path('anchors', f'{f:04d}-{key}.png')
        write(p, best['img'])
        self.stats['anchors_generated'] += 1
        self.ledger.put(key, step=step, status='done', frame=f, files=files(p), seed=seed, style=sha256_file(style) if style else None,
                        references=[{k: r.get(k) for k in ('object', 'bin', 'frame', 'shot', 'angle_deg', 'path')} for r in ref_rows],
                        candidates=[{k: v for k, v in c.items() if k != 'img'} for c in scored], chosen=scored.index(best),
                        chosen_by='memory' if by_memory else 'geometry' if through or not self.gate else 'least shortfall', gate=self.gate,
                        rejected=rejected, finding=finding)
        return read(p, 3), key

    def inpaint(self, f, base, mask, key, denoise=None, purpose='region.inpaint'):
        """The model repaints base under mask; outside it base stays exactly as it was (a feathered composite)."""
        denoise = self.inpaint_denoise if denoise is None else denoise
        refs = self.references(f)[0] if self.inpaint_references else []
        img, receipt = self._model(f'{purpose} {f}', key, lambda k: self.worker.edit(base, self.prompt, mask=mask, denoise=denoise, references=refs,
                                                                                    seed=self.seed + f, key=k, purpose=purpose))
        self._count(receipt)
        a = feather(mask, 3)[:, :, None]
        return (base * (1 - a) + img * a).astype('float32'), receipt

    def anchor_update(self, f, prev, prev_picture, prev_key, style=None):
        """The previous anchor carried to frame f; what it cannot give taken from the appearance memory where the
        surface has been seen before; what is left inpainted: the next anchor agrees with everything accepted so far
        wherever the geometry says they show the same thing. Generated afresh when most of the frame is still new."""
        version = self.memory.version() if self.memory is not None else None
        key = keyof(self.base, 'anchor.update', f, prev, self.version(prev_key), self.seed, self.fresh_above, self.inpaint_denoise, version, self.inpaint_references)
        done = self.ledger.valid(key)
        if done:
            self.stats['steps_reused'] += 1
            return read(done['files'][0]['path'], 3), key
        state = self.engine.chain(prev, 0, list(range(prev + 1, f + 1)) if f > prev else list(range(prev - 1, f - 1, -1)))[f]
        carried = self.engine.render(state, {0: (prev, prev_picture)})
        hole = (state.conf < MEDIUM) | ~np.isfinite(carried[:, :, 0])
        unreached = round(float(hole.mean()), 4)
        recalled = np.zeros(hole.shape, dtype=bool)
        if self.memory is not None and hole.any():
            got = self.memory.lookup(f, want=hole)
            recalled = hole & (got['conf'] >= MEDIUM) & np.isfinite(got['image'][:, :, 0])
            carried = np.where(recalled[:, :, None], got['image'], carried)
            hole = hole & ~recalled
            self.stats['memory_fill_px'] += int(recalled.sum())
        share = float(hole.mean())
        account = {'from_frame': prev, 'unreached_share': unreached, 'from_memory_share': round(float(recalled.mean()), 4), 'hole_share': round(share, 4)}
        p = self.path('anchors', f'{f:04d}-{key}.png')
        if share > self.fresh_above:
            picture, fresh_key = self.anchor_fresh(f, style=style)
            write(p, picture)
            self.ledger.put(key, step='anchor.update', status='done', frame=f, files=files(p), **account,
                            how=f'generated afresh: {share:.0%} of the frame has no history', fresh=fresh_key)
            return read(p, 3), key
        base = fill(carried, ~hole, self.pkg.ids(f))
        receipt, made = None, np.zeros(hole.shape, dtype=bool)
        if erode(hole, self.thick).sum() >= self.repair_share * hole.size:
            made = grow(hole, 3)
            picture, receipt = self.inpaint(f, base, made, key, purpose='anchor.update')
        else:
            picture = base
            self.stats['cpu_fills'] += 1
        write(p, picture)
        new = self.path('anchors', f'{f:04d}-{key}-new.png')
        write(new, made.astype('float32'))
        self.stats['anchors_updated'] += 1
        self.ledger.put(key, step='anchor.update', status='done', frame=f, files=files(p, new), new_mask=new, **account,
                        how='carried, holes inpainted' if receipt else 'carried, slivers filled on the CPU', receipt=receipt,
                        high_share=round(float((state.conf >= HIGH).mean()), 4))
        return read(p, 3), key

    # ---- intervals -------------------------------------------------------------------------------------------------------
    def interval(self, a, b, A, B, key_a, key_b, repair='model'):
        """The frames strictly between anchors a and b. Returns {frame: path}."""
        version = self.memory.version() if self.memory is not None else None
        key = keyof(self.base, 'interval', a, b, self.version(key_a), self.version(key_b), repair, self.thick, self.repair_share, self.inpaint_denoise,
                    version, self.prefer_memory, self.inpaint_references)
        done = self.ledger.valid(key)
        if done:
            self.stats['steps_reused'] += 1
            if self.memory is not None:            # what this interval's repairs added to the memory, added again as it was
                for row in json.load(open(done['files'][0]['path']))['rows']:
                    if row.get('repair') == 'model':
                        p = done['frames'][str(row['frame'])]
                        hole = mask_of(os.path.join(os.path.dirname(os.path.dirname(p)), 'holes', os.path.basename(p)))
                        self.remember(row['frame'], keyof(key, row['frame'], 'repair'), mask=grow(hole, 3), source='repair', path=p)
            return {int(k): v for k, v in done['frames'].items()}
        root = f'intervals/{a:04d}-{b:04d}-{key}'
        out, rows, made = {}, [], {}

        def fix(m, r):
            hole = r['hole']
            base = fill(r['image'], ~hole, self.pkg.ids(m))
            thick = erode(hole, self.thick)
            if repair == 'model' and thick.sum() >= self.repair_share * hole.size:
                made[m] = grow(hole, 3)
                picture, receipt = self.inpaint(m, base, made[m], keyof(key, m, 'repair'))
                regions = blocks(grow(thick, 2))
                self.stats['model_repairs'] += 1
                self.stats['repair_regions'] += len(regions)
                rows.append({'frame': m, 'repair': 'model', 'regions': regions, 'run': receipt.get('run'), 'replayed': receipt.get('replayed')})
                return picture
            self.stats['cpu_fills'] += 1
            rows.append({'frame': m, 'repair': 'cpu', 'hole_px': int(hole.sum())})
            return base

        def keep(m, r):
            img = r['image']
            if not np.all(np.isfinite(img)):
                img = fill(img, np.all(np.isfinite(img), axis=2), self.pkg.ids(m))
            p = self.path(root, 'frames', f'{m:04d}.png')
            write(p, img)
            write(self.path(root, 'conf', f'{m:04d}.png'), np.clip(r['conf'], 0, 1), bits=16)
            write(self.path(root, 'holes', f'{m:04d}.png'), r['hole'].astype('float32'))
            if r['stats']['hole_share'] == 0:
                self.stats['frames_reused_as_carried'] += 1
            out[m] = p
            rows.append({'frame': m, 'stats': r['stats']})
            self.stats['memory_fill_px'] += int(round(r['stats'].get('from_memory_share', 0) * r['hole'].size))
            if m in made:                           # what the model made here is remembered for every later frame that shows it
                self.remember(m, keyof(key, m, 'repair'), mask=made[m], source='repair', path=p)

        recall = (lambda m, want: self.memory.lookup(m, want)) if self.memory is not None else None
        Interval(self.engine, a, b, A, B, memory=recall, prefer_memory=self.prefer_memory).run(repair=fix, min_area=0.0, on_frame=keep)
        p = self.path(root, 'interval.json')
        json.dump({'a': a, 'b': b, 'key': key, 'rows': rows}, open(p, 'w'), indent=1, default=str)
        self.ledger.put(key, step='interval', status='done', a=a, b=b, files=files(p, *out.values()), frames={str(k): v for k, v in out.items()},
                        anchors=[key_a, key_b], repair=repair)
        return out

    # ---- modes -----------------------------------------------------------------------------------------------------------
    def mode_a(self):
        out = {}
        for f in self.frames:
            img, key = self.anchor_fresh(f, seed=self.seed, candidates=1, step='frame.generate')
            out[f] = self.ledger.entries[key]['files'][0]['path']
            self.progress('frames', len(out), len(self.frames))
        return out, {'anchors': list(self.frames)}

    # ---- frame by frame from the animation (mode E) -------------------------------------------------------------------
    def settled(self, f):
        """Where a generated picture of frame f can be taken as the surface the geometry names there. Not the band
        around a character: a generated person is wider than the mannequin (a coat, hair), so the pixels beside the
        mannequin show the person, not the wall the geometry has there (remembered as wall, they came back as a dark
        figure standing beside the man: mode D on the walk). Not the mannequin's own rim either, where the picture may
        show what is behind it."""
        ids = self.pkg.ids(f)
        figure = np.isin(ids, sorted(self.pkg.deforming))
        if not figure.any():
            return np.ones(ids.shape, dtype=bool)
        return ~(self.beside(f) & ~figure) & (~figure | erode(figure, 2))

    def beside(self, f):
        """The characters of frame f with the band around each where a generated person may stand outside the
        mannequin: half the mannequin's width (a coat's skirt and a head of hair reached 25 px beyond a mannequin 80 px
        wide and were remembered as wall, 16 px having been allowed: the walk, frames 6 and 7), at least 1/40 of the frame."""
        ids = self.pkg.ids(f)
        out = np.zeros(ids.shape, dtype=bool)
        for oid in sorted(self.pkg.deforming):
            on = ids == oid
            if on.any():
                xs = np.flatnonzero(on.any(axis=0))
                out |= grow(on, max(6, self.pkg.width // 40, (int(xs[-1]) - int(xs[0]) + 1) // 2))
        return out

    def guide(self, f):
        """Picture 1 for frame f: its clay frame, painted with what the appearance memory holds of the surfaces it
        shows (from the accepted picture that shows each best; else the atlas's cell colour; else the clay). The pose,
        camera and layout are the animation's; the look is what was accepted before. Returns (picture, account)."""
        clay = self.pkg.clay(f)
        account = {'from_views': 0.0, 'from_atlas': 0.0}
        if self.guide_from == 'clay' or self.memory is None or not (self.memory.records or self.memory.primed):
            return clay, account
        got = self.memory.lookup(f)
        views = (got['conf'] >= MEDIUM) & np.isfinite(got['image'][:, :, 0])
        atlas, used = self.memory.recall(f)
        cells = ~views & (used > 0) & np.isfinite(atlas[:, :, 0]) & self.guide_atlas
        tinted = np.zeros_like(views)
        if self.guide_from in ('scene', 'tint'):
            # the characters stay clay: painted, the model keeps the mannequin's own shape under the remembered texture
            # (a thin figure with a coat printed on it: the walk, frames 2 to 12); their look comes from the bank's crops
            figure = np.isin(self.pkg.ids(f), sorted(self.pkg.deforming))
            views, cells = views & ~figure, cells & ~figure
            if self.guide_from == 'tint' and figure.any():
                # ... and, tinted, the colour their surface was first seen with (the atlas's coarse cells: which garment
                # is where, no texture to keep), under the clay's own shading; a side never seen stays grey
                coarse, level = self.memory.recall(f, TINT)
                tinted = figure & (level > 0) & np.isfinite(coarse[:, :, 0])
                if tinted.any():
                    shade = clay.mean(axis=2, keepdims=True) / max(float(np.median(clay[figure].mean(axis=1))), 1e-3)
                    clay = np.where(tinted[:, :, None], np.clip(np.nan_to_num(coarse) * shade, 0, 1), clay)
        out = np.where(views[:, :, None], np.nan_to_num(got['image']), np.where(cells[:, :, None], np.nan_to_num(atlas), clay)).astype('float32')
        account = {'from_views': round(float(views.mean()), 4), 'from_atlas': round(float(cells.mean()), 4)}
        if self.guide_from == 'tint':
            account['tinted'] = round(float(tinted.mean()), 4)
        return out, account

    def surface_query(self, f):
        """The lookup made before frame f is generated: per object it shows, the share of that surface the memory already
        holds (`seen`), and for a character the side it is seen from and whether the bank has a crop of that side. What
        is not held is what the model is asked to make up; the shot's record says so frame by frame."""
        if self.memory is None:
            return None
        per, _ = self.memory.coverage(f)
        g = self.memory.geometry(f)
        for name, row in per.items():
            oid = self.pkg.objects[name]['id']
            facing, _ = g.facing(oid)
            if facing is not None:
                b = '-'.join(str(x) for x in direction_bin(facing))
                row.update(side=b, side_in_bank=b in self.memory.bank.get(name, {}), character=oid in self.pkg.deforming)
        px = max(sum(r['px'] for r in per.values()), 1)
        return {'version': self.memory.version(), 'known_share': round(sum(r['px'] * r['seen'] for r in per.values()) / px, 4), 'objects': per}

    def frame_generate(self, f):
        """frame.generate: frame f from its own animation frame. The model gets the guide (the clay frame painted with
        the memory), the bank's crops of the characters it shows, and a prompt that says which picture is what. The
        first frame sets the look: several candidates, the geometry gate, one more batch when none passes. Every other
        frame: one candidate; when it misses the gate, one more with another seed (gate_rounds), then the nearest to
        passing is kept and the miss is a finding. The accepted picture's unseen surfaces go into the memory.
        Returns (picture, key)."""
        first = f == self.frames[0] if self.memory is None else not (self.memory.records or self.memory.primed)
        t0 = time.time()
        query = self.surface_query(f)
        guide, account = self.guide(f)
        painted = account['from_views'] + account['from_atlas'] > 0
        ref_rows = [r for r in self.memory.references(f, limit=self.reference_crops) if r['character']] if self.memory is not None and self.reference_crops else []
        refs, roles = [r['path'] for r in ref_rows], ['character'] * len(ref_rows)
        if self.structure:
            sp = self.path('structure', f'{f:04d}-{self.structure}.png')
            if not os.path.exists(sp):
                write(sp, structure_picture(self.pkg, f, self.structure))
            refs.append(sp)
            roles.append(self.structure)
        prompt = with_roles(self.prompt, roles, painted, mannequin=painted and bool(self.pkg.deforming) and {'scene': True, 'tint': 'tint' if account.get('tinted') else True}.get(self.guide_from, False))
        n = self.look_candidates if first else 1
        key = keyof(self.base, 'frame.generate', 'E', f, self.seed, n, hashlib.sha256(np.ascontiguousarray(guide).tobytes()).hexdigest(),
                    [sha256_file(p) for p in refs], hashlib.sha256(prompt.encode()).hexdigest(), self.gate, self.gate_rounds, self.megapixels)
        done = self.ledger.valid(key)
        if done:
            self.stats['steps_reused'] += 1
            return read(done['files'][0]['path'], 3), key
        geo = geometry_edges(self.pkg, f)
        outlines = silhouettes(self.pkg, f, sorted(self.pkg.deforming))
        known = np.abs(guide - self.pkg.clay(f)).max(axis=2) > 0 if painted else None
        scored, rounds = [], 0
        while True:
            k, sd = (key, self.seed) if rounds == 0 else (f'{key}-gate{rounds}', self.seed + 7919 * rounds)
            got = self._model(f'frame.generate {f}', k, lambda kk: self.worker.anchor(
                guide, prompt, how='reference', references=refs, seed=sd, count=n, key=kk, megapixels=self.megapixels, purpose='frame.generate'))
            for img, receipt in got:
                self._count(receipt)
                row = {**self.score(f, img, geo, outlines), 'batch': rounds, 'receipt': receipt, 'img': img}
                if known is not None and known.any():       # how far the picture is from what it was told to keep
                    row['guide_error'] = round(float(np.abs(img - guide).mean(axis=2)[known].mean()), 5)
                scored.append(row)
            for c in scored:
                c['missed'] = self.passes(c)
            if any(not c['missed'] for c in scored) or not self.gate or rounds >= self.gate_rounds:
                break
            rounds += 1
            self.stats['frames_retried'] += 1
            self.log(f'frame.generate {f}: not on the geometry ({scored[-1]["missed"]}); one more with another seed')
        best, by_memory = self.pick(scored)
        rejected = []
        for i, c in enumerate(scored):
            if c is best:
                continue
            kept = self.path('generated', 'rejected', f'{f:04d}-{key}-{i}.png')
            write(kept, c['img'])
            metric, value, threshold = c['missed'][0] if c['missed'] else ('memory.palette', c['memory']['palette'], best['memory']['palette']) if by_memory \
                else ('lift_3px', c['lift_3px'], best['lift_3px'])
            rejected.append({'run': c['receipt'].get('run'), 'path': kept, 'seed': c['receipt'].get('seed'), 'metric': metric, 'value': value,
                             'threshold': threshold, 'reason': 'does not follow the geometry (below the gate)' if c['missed'] else
                             'the kept candidate agrees better with the appearance memory' if by_memory else 'the kept candidate follows the geometry better'})
        finding = None
        if best['missed']:
            metric, value, threshold = max(best['missed'], key=miss)
            finding = {'kind': 'GEOMETRY_MISMATCH', 'metric': metric, 'value': value, 'threshold': threshold,
                       'detail': f'no candidate of {len(scored)} in {rounds + 1} batches follows the geometry; the nearest was kept'}
            self.stats['gate_misses'] += 1
        p = self.path('generated', f'{f:04d}-{key}.png')
        write(p, best['img'])
        g = self.path('guides', f'{f:04d}-{key}.png')
        write(g, guide)
        self.stats['frames_generated'] += 1
        self.ledger.put(key, step='frame.generate', mode='E', status='done', frame=f, files=files(p, g), seed=self.seed, guide={'path': g, **account},
                        references=[{k: r.get(k) for k in ('object', 'bin', 'frame', 'shot', 'angle_deg', 'path')} for r in ref_rows],
                        candidates=[{k: v for k, v in c.items() if k != 'img'} for c in scored], chosen=scored.index(best),
                        chosen_by='memory' if by_memory else 'least shortfall' if best['missed'] else 'geometry', gate=self.gate,
                        megapixels=self.megapixels, rejected=rejected, finding=finding, memory=query, structure=self.structure,
                        seconds=round(time.time() - t0, 1))
        return read(p, 3), key

    def remember_frame(self, f, key):
        """An accepted frame into the memory: only the surfaces it shows that the memory has not seen with this detail
        (what it has stays as first accepted, so the look cannot drift frame by frame), and only where the picture can
        be taken as the surface (settled). The picture itself is kept as a view when it adds enough to be worth it."""
        if self.memory is None:
            return None
        _, seen = self.memory.coverage(f)
        new = self.settled(f) & ~seen
        share = float(new.mean())
        first = not self.memory.records
        if not first and share < 0.0005:
            return {'new_share': round(share, 4), 'kept': False}
        # kept as a view however little it adds (the guide paints from views; from the atlas's cell colours alone the
        # strip a character walks out of came back as blocks: 11 % of the guide by frame 12 of the walk)
        self.remember(f, key, mask=new, source='frame', keep=True, bank=first or share >= 0.01)
        return {'new_share': round(share, 4), 'kept': True}

    def memory_checkpoint(self, f, key, remembered):
        """memory.checkpoint: what the memory holds once frame f is in it, as a hash, in the ledger beside the frame. The
        memory is not stored a second time: a resumed render builds it again from the accepted frames, and this line is
        how it knows it built the same one (else it says so, and the frames after are made again: their keys differ)."""
        if self.memory is None:
            return None
        version, ck = self.memory.version(), f'{key}-memory'
        old = self.ledger.entries.get(ck)
        if old and old.get('version') == version:
            return old
        if old:
            self.log(f'memory.checkpoint {f}: the memory rebuilt from the ledger ({version}) is not the one recorded ({old.get("version")}); the frames after it are made again')
        if len(self.memory.records) % 12 == 1:
            self.memory.save()      # appearance.json while the shot runs: what a reader of the record sees is at most 12 views old
        return self.ledger.put(ck, step='memory.checkpoint', status='done', frame=f, version=version, views=len(self.memory.records),
                               replaces=old.get('version') if old else None, **(remembered or {}))

    def mode_e(self):
        out, keys, remembered = {}, {}, {}
        for f in self.frames:
            _, keys[f] = self.frame_generate(f)
            remembered[f] = self.remember_frame(f, keys[f])
            self.memory_checkpoint(f, keys[f], remembered[f])
            out[f] = self.ledger.entries[keys[f]]['files'][0]['path']
            self.progress('frames', len(out), len(self.frames))
        return out, {'anchors': [self.frames[0]], 'frame_keys': keys, 'remembered': remembered}

    def mode_bd(self, anchors, update, repair):
        """Anchors and the intervals between them, in shot order: each anchor, then the frames before it."""
        pictures, keys = {}, {}
        first = anchors[0]
        pictures[first], keys[first] = self.anchor_fresh(first)
        self.remember_anchor(first, keys[first])
        style = self.ledger.entries[keys[first]]['files'][0]['path']
        out = {first: style}
        for prev, f in zip(anchors, anchors[1:]):
            if update:
                pictures[f], keys[f] = self.anchor_update(f, prev, pictures[prev], keys[prev], style=style)
            else:
                pictures[f], keys[f] = self.anchor_fresh(f, style=style)
            self.remember_anchor(f, keys[f])
            out[f] = self.ledger.entries[keys[f]]['files'][0]['path']
            if f - prev > 1:
                out.update(self.interval(prev, f, pictures[prev], pictures[f], keys[prev], keys[f], repair=repair))
            self.progress('frames', len(out), len(self.frames))
        return out, {'anchors': anchors, 'anchor_keys': keys}

    def mode_c(self):
        first = self.frames[0]
        picture, key = self.anchor_fresh(first)
        out = {first: self.ledger.entries[key]['files'][0]['path']}
        for f in self.frames[1:]:
            k = keyof(self.base, 'frame.c', f, self.version(key), self.refine_denoise)
            done = self.ledger.valid(k)
            if done:
                self.stats['steps_reused'] += 1
                picture, key, out[f] = read(done['files'][0]['path'], 3), k, done['files'][0]['path']
                continue
            state = self.engine.step(self.engine.start(f - 1, 0), f)
            carried = self.engine.render(state, {0: (f - 1, picture)})
            hole = (state.conf < MEDIUM) | ~np.isfinite(carried[:, :, 0])
            medium = ~hole & (state.conf < HIGH)
            base = fill(carried, ~hole, self.pkg.ids(f))
            mask = grow(hole | medium, 2)
            receipt = None
            if mask.any():
                picture, receipt = self.inpaint(f, base, mask, k, denoise=self.refine_denoise, purpose='frame.refine')
            else:
                picture = base
                self.stats['frames_reused_as_carried'] += 1
            p = self.path('modeC', f'{f:04d}-{k}.png')
            write(p, picture)
            self.ledger.put(k, step='frame.c', status='done', frame=f, files=files(p), mask_share=round(float(mask.mean()), 4), receipt=receipt)
            picture, key, out[f] = read(p, 3), k, p          # as the file holds it: a resumed run goes on from the same values
            self.progress('frames', len(out), len(self.frames))
        return out, {'anchors': [first]}

    # ---- the whole sequence --------------------------------------------------------------------------------------------
    def render_sequence(self, mode='D', verify=True, repair_rounds=1):
        """Render the shot in a mode, write frames/frame_NNNNNN.png and status.json; resume from the ledger."""
        if mode not in MODES:
            raise ValueError(f'mode is one of {MODES}')
        started = time.time()
        # one render per working directory: two would write the same ledger, frames and status
        lock = open(os.path.join(self.dir, '.render.lock'), 'a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise Busy(f'another render is writing {self.dir}; nothing was started')

        def stop(signum, _frame):
            if getattr(self.worker, 'calling', False):
                # a call of the worker is out (a submit or a look: seconds). Cut here, a submit could leave a job no
                # record names: the call ends, the worker cancels what it started, and its error is the cancel
                self.worker.stopping = True
                return
            self.worker.stop()
            raise Cancelled(f'signal {signum}')
        previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
        self.status('running', mode=mode, started=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
        try:
            t0 = time.time()
            if mode in ('D', 'E'):
                self.start_memory()
            if mode == 'A':
                out, info = self.mode_a()
            elif mode == 'E':
                out, info = self.mode_e()
            elif mode == 'C':
                out, info = self.mode_c()
            else:
                if mode == 'B':
                    plan = planner.fixed(Package(self.pkg.root, scale=self.plan_scale), self.fixed_every)
                    anchors = [f for f in plan['anchors'] if f in self.frames]
                else:
                    plan = self.plan()
                    anchors = plan['anchors']
                self.stats['stage_seconds']['plan'] = round(time.time() - t0, 1)
                out, info = self.mode_bd(anchors, update=(mode == 'D'), repair='model' if mode == 'D' and self.model_repair else 'cpu')
                info['plan'] = {k: plan.get(k) for k in ('preset', 'floors', 'anchors', 'cost', 'why')}
            self.stats['stage_seconds']['render'] = round(time.time() - t0, 1)
            seq = self.assemble(out)
            self.manifest(seq)
            appearance = self.keep_memory()
            report = None
            if verify:
                from . import verify as verifier
                t1 = time.time()
                report = verifier.verify_sequence(self, seq, mode=mode, anchors=info.get('anchors'), thresholds=self.thresholds)
                if mode == 'D' and repair_rounds:
                    report = self.selective_repair(report, seq, rounds=repair_rounds)
                self.stats['stage_seconds']['verify'] = round(time.time() - t1, 1)
            missing = delivered(self.dir, len(self.frames))['problems']
            if missing:
                raise RenderError(f'the frames written do not match their record: {missing[:3]}')
            body = self.status('done', mode=mode, frames=len(seq), anchors=info.get('anchors'), seconds=round(time.time() - started, 1),
                               verify=None if report is None else {'path': report.get('path'), 'counts': report.get('counts')}, plan=info.get('plan'),
                               appearance=appearance)
            return body
        except Cancelled as error:
            self.status('cancelled', mode=mode, reason=str(error))
            raise
        except (RenderError, WorkerError) as error:
            if isinstance(error, WorkerError) and self.worker.stopping:     # stopped outside a retried step: still a cancel
                self.status('cancelled', mode=mode, reason=str(error))
                raise Cancelled(str(error)) from error
            self.status('failed', mode=mode, reason=str(error))
            raise
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
            lock.close()

    def start_memory(self):
        """Mode D's appearance memory and geometry gate. The gate is the baseline's (frames generated alone, measured);
        without a baseline there is none and candidates are only ranked."""
        from . import verify as verifier
        T = self.thresholds if self.thresholds is not None else verifier.load_thresholds()
        if T and T.get('anchor_lift_3px') is not None:
            self.gate = {'lift_3px': T['anchor_lift_3px'], 'silhouette': T.get('anchor_silhouette')}
        if self.use_memory and self.pkg.canon_objects:
            # the baseline's surface threshold is what an observation may differ from the memory by ({}: no baseline,
            # nothing is called a conflict)
            self.memory = Memory(self.pkg, root=os.path.join(self.dir, 'appearance'), log=self.log, thresholds=T or {})
            known = os.path.join(self.dir, 'appearance', 'primed')
            if self.assets and not os.path.isdir(known):
                # what earlier shots kept of this shot's assets (the appearance store: by uid, held against the scene
                # snapshot), as it was when this shot started: a resumed run starts from the same, whatever this shot
                # or others have added to the store since
                os.makedirs(os.path.dirname(known), exist_ok=True)
                Store(self.assets).checkout(self.pkg, known)
            if os.path.isdir(known):
                primed = self.memory.prime(known)
                self.log(f'appearance memory: {len(primed)} assets known from earlier shots: {primed}')
                for u in (self.memory.origin or {}).get('unused') or []:
                    self.log(f"appearance memory: {u['name']} is in the store and is not used: {u['code']}: {u['why']}. {u['do']}")

    def keep_memory(self):
        if self.memory is None:
            return None
        if self.assets:
            # into the store as its next version; the journal's row names this shot, its ledger and the memory version
            # the shot's checkpoints carry
            self.memory.kept = Store(self.assets).commit(self.memory, by={'shot': self.dir, 'ledger': self.ledger.path, 'memory_version': self.memory.version()})
        path = self.memory.save()
        s = self.memory.summary()
        kept = self.memory.kept or {}
        return {'path': path, 'views': len(s['views']), 'references': len(s['references']), 'primed': sorted(self.memory.primed),
                'without_memory': s['without_memory'], 'assets_kept': kept.get('objects', 0), 'assets': self.assets,
                'store': {k: kept.get(k) for k in ('version', 'before', 'changed', 'journal', 'concurrent') if k in kept} if kept else None,
                'conflicts': len(s['conflicts']), 'unused': [{k: u.get(k) for k in ('name', 'code')} for u in (self.memory.origin or {}).get('unused') or []]}

    def assemble(self, out):
        """frames/frame_000001.png ... for the shot's frames in order (the first frame of the shot is 1)."""
        missing = [f for f in self.frames if f not in out]
        if missing:
            raise RenderError(f'frames without a picture: {missing[:10]}')
        root = os.path.join(self.dir, 'frames')
        os.makedirs(root, exist_ok=True)
        seq = {}
        for i, f in enumerate(self.frames, start=1):
            dst = os.path.join(root, f'frame_{i:06d}.png')
            tmp = dst + '.tmp'
            shutil.copyfile(out[f], tmp)
            os.replace(tmp, dst)
            seq[f] = dst
        for name in os.listdir(root):
            if name.startswith('frame_') and name.endswith('.png') and int(name[6:12]) > len(self.frames):
                os.remove(os.path.join(root, name))
        return seq

    def manifest(self, seq):
        """frames.json: every delivered frame with its hash, so 'done' can be checked against the files later."""
        p = os.path.join(self.dir, 'frames.json')
        body = {'renderer': VERSION, 'package': self.package_sha, 'size': [self.pkg.width, self.pkg.height],
                'frames': [{'frame': f, 'file': os.path.relpath(seq[f], self.dir), 'sha256': sha256_file(seq[f])} for f in self.frames]}
        json.dump(body, open(p + '.tmp', 'w'), indent=1)
        os.replace(p + '.tmp', p)

    def selective_repair(self, report, seq, rounds=1, budget=12):
        """The verifier's findings that a local repair can address, repaired frame by frame in order, then verified again.
        A region that flickers takes the frame before it, carried here by the geometry (CPU). A region the model must
        make again (an occlusion error, a failed inpaint) is first taken from the frame before it where that frame was
        just repaired and the geometry carries it here, so one repair serves the frames after it; what is left is
        inpainted on the V100 with a new seed. At most `rounds` rounds and `budget` V100 calls a round; what is not
        repaired stays in the report with the reason."""
        from . import verify as verifier
        for rnd in range(rounds):
            todo = [f for f in report.get('findings', []) if f.get('repairable')]
            if not todo:
                break
            by_frame = {}
            for finding in todo:
                by_frame.setdefault(finding['frame'], []).append(finding)
            calls, left, fixed = 0, [], {}
            level = (report.get('thresholds') or {}).get('flicker_block')
            for f, items in sorted(by_frame.items()):
                img = read(seq[f], 3)
                none = np.zeros(img.shape[:2], dtype=bool)
                carry, make, take, carried, usable = none.copy(), none.copy(), none, None, none
                if f - 1 in seq:
                    state = self.engine.step(self.engine.start(f - 1, 0), f)
                    before = np.concatenate([read(seq[f - 1], 3), fixed.get(f - 1, none).astype('float32')[:, :, None]], axis=2)
                    carried = self.engine.render(state, {0: (f - 1, before)})
                    usable = (state.conf >= MEDIUM) & np.isfinite(carried[:, :, 0])
                for it in items:
                    x0, y0, x1, y1 = it['box']
                    box = none.copy()
                    box[y0:y1, x0:x1] = True
                    if it['repair'] != 'carry':
                        make |= box
                        continue
                    here = box & usable
                    if level is not None and f - 1 in fixed and here.any() and float(np.abs(img - np.nan_to_num(carried[:, :, :3])).mean(axis=2)[here].mean()) <= level:
                        continue                      # it differed from a frame that has just been repaired, and no longer does
                    carry |= box
                out, how = img.copy(), []
                if carried is not None:
                    served = make & usable & (np.nan_to_num(carried[:, :, 3]) > 0.5)        # made again a frame ago, visible here
                    take = (carry & usable) | served
                    if take.any():
                        w = feather(take)[:, :, None] * usable[:, :, None]
                        out = out * (1 - w) + np.nan_to_num(carried[:, :, :3]) * w
                        how.append('carried')
                    make &= ~served
                key = keyof(self.base, 'repair.selective', f, sha256_file(seq[f]), rnd)
                receipt = None
                if make.any():
                    if calls >= budget:
                        left.append({'frame': f, 'reason': f'the round\'s budget of {budget} V100 repairs is spent'})
                        make[:] = False
                    else:
                        calls += 1
                        out, receipt = self.inpaint(f, out, grow(make, 2), key, purpose='region.inpaint')
                        self.stats['model_repairs'] += 1
                        how.append('inpainted')
                if not how:
                    continue
                fixed[f] = take | make
                p = self.path('repairs', f'{f:04d}-{key}.png')
                write(p, out)
                write(self.path('repairs', f'{f:04d}-{key}-before.png'), img)
                self.ledger.put(key, step='repair.selective', status='done', frame=f, files=files(p), findings=[it['kind'] for it in items], how=how,
                                boxes=[it['box'] for it in items], receipt=receipt)
                tmp = seq[f] + '.tmp'
                shutil.copyfile(p, tmp)
                os.replace(tmp, seq[f])
            self.stats['selective_repairs'] = self.stats.get('selective_repairs', 0) + len(fixed)
            report = verifier.verify_sequence(self, seq, mode='D', anchors=report.get('anchors'), previous=report, round=rnd + 1, thresholds=self.thresholds,
                                              extra={'repaired_frames': sorted(fixed), 'not_repaired': left, 'v100_repairs': calls})
            self.manifest(seq)
        return report


def delivered(workdir, expect=None):
    """What a finished workdir says it holds against what is there: {'ok', 'frames', 'problems'}. A status of 'done'
    with a frame missing or changed is a problem here, whatever the status file says."""
    problems = []
    try:
        body = json.load(open(os.path.join(workdir, 'frames.json')))
    except (OSError, ValueError) as error:
        return {'ok': False, 'frames': 0, 'problems': [f'no frames.json: {error}']}
    for row in body['frames']:
        p = os.path.join(workdir, row['file'])
        if not os.path.exists(p):
            problems.append(f"{row['file']} is missing")
        elif sha256_file(p) != row['sha256']:
            problems.append(f"{row['file']} is not the frame that was written")
    if expect is not None and len(body['frames']) != expect:
        problems.append(f"{len(body['frames'])} frames recorded, {expect} expected")
    return {'ok': not problems, 'frames': len(body['frames']), 'problems': problems}
