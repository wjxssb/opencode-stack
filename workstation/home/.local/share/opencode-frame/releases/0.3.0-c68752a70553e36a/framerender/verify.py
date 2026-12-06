"""Temporal Consistency Verifier (2026-11-09, the user: "不要只比较相邻帧像素差异。应先使用 Motion Vector 或重投影进行对齐，再计算
误差 … 不能只输出一个综合分数").

A rendered sequence measured against its Geometry Package, check by check, each with its own numbers:

  geometry   every frame's edges against the geometry's (pixel alignment, measures.edge_lift at 3 px); the whole-frame
             shift that would line them up best (a displaced camera)
  flicker    frame t against frame t-1 carried to t by the geometry, where that carry is trusted: the error left is what
             the motion does not explain. Beside it the uncompensated difference, and the same error for the clay
             pictures (what a geometry-true render of this shot leaves: shading, resampling)
  drift      the same over SPAN frames (texture sliding slowly: each step small, the sum not), and the frame's detail
             (Laplacian energy) against that of the span's first frame carried here (blur building up)
  identity   the colour of each deforming object (a character's body, coat, hair), shading divided out, against its
             median over the shot. No face model is installed: facial identity is NOT measured, and the report says so
  surface    every frame against what its surfaces looked like when the shot first showed them (appearance.Memory: the
             same surface point by its canonical coordinates, not by following frames): a coat that comes back from
             behind an arm, or a face of a box the camera returns to, in other colours or with another texture. For a
             character this is its identity as far as it can be measured here; it sees what the frame-to-frame checks
             cannot, because the frames in between never showed the surface
  occlusion  where a pixel shows another object than it did a frame before and has no history, the picture must have
             changed: a ghost is the old picture left standing there
  repair     the regions that were holes: a seam around them, a smooth fill where there should be texture, flicker in
             them
  model      frames that are not pictures at all (flat, black, not finite, the wrong size)

Each failed check is a finding: kind (GEOMETRY_MISMATCH, CAMERA_MISMATCH, TEXTURE_DRIFT, IDENTITY_DRIFT,
TEMPORAL_FLICKER, OCCLUSION_ERROR, INPAINT_FAILURE, MODEL_FAILURE), frame, box, the metric with its value and threshold,
an evidence picture (the frame, what it was compared with, the error), and what to do about it.

Thresholds are not built in. thresholds_from(clean, noisy, generated) places each between the measured level of a
sequence known to be consistent and one known not to be (their geometric mean), or a stated margin above the consistent
one when there is no second; what a generated picture's edges reach against the geometry is taken from generated frames
(each made alone from its clay picture). baseline.json beside this file holds the ones measured on the walk shot, with
the numbers they came from.
"""
import json
import os

import numpy as np

from .appearance import surface_consistency
from .imageio import read, write
from .measures import dilate, edge_lift, geometry_edges, luminance, picture_edges, silhouettes, sobel
from .reproject import Engine, HIGH, MEDIUM

KINDS = ('GEOMETRY_MISMATCH', 'CAMERA_MISMATCH', 'TEXTURE_DRIFT', 'IDENTITY_DRIFT', 'TEMPORAL_FLICKER', 'OCCLUSION_ERROR',
         'INPAINT_FAILURE', 'MODEL_FAILURE')
SPAN = 6
BASELINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'baseline.json')
SUGGEST = {
    'GEOMETRY_MISMATCH': 'generate this frame again from its clay reference (another seed), or carry it from the nearest aligned anchor',
    'CAMERA_MISMATCH': 'the whole frame is displaced: generate it again from its clay reference; do not carry it to other frames',
    'TEXTURE_DRIFT': 'put an anchor inside this span, or make the anchors on both sides agree (update one from the other) and carry again',
    'IDENTITY_DRIFT': 'generate the anchors of these frames again with the first anchor and the object\'s reference crops, then carry again',
    'TEMPORAL_FLICKER': 'replace the region with the previous frame carried here by the geometry',
    'OCCLUSION_ERROR': 'inpaint the uncovered region (the picture kept what stood there before)',
    'INPAINT_FAILURE': 'inpaint the region again with another seed and a wider mask; if it fails twice, add an anchor at this frame',
    'MODEL_FAILURE': 'the model gave no usable picture: run the frame again; if it repeats, stop and check the worker',
}
REPAIR = {'TEMPORAL_FLICKER': 'carry', 'OCCLUSION_ERROR': 'inpaint', 'INPAINT_FAILURE': 'inpaint'}     # of a region; a whole frame is not a local repair
WHOLE = ('MODEL_FAILURE', 'CAMERA_MISMATCH', 'GEOMETRY_MISMATCH')


def load_thresholds(path=None):
    path = path or BASELINE
    if os.path.exists(path):
        body = json.load(open(path))
        return {**body['thresholds'], 'source': path}
    return None


def thresholds_from(clean, noisy=None, generated=None, margin=3.0):
    """Thresholds from the summary of a sequence known to be consistent, of one known not to be (noisy) and of frames
    each generated alone (generated: what the model's pictures reach against the geometry). 'between' = the geometric
    mean of the consistent sequence's worst frame and the other's median; without the other, margin x the worst."""
    def between(lo, hi, least):
        lo = max(float(lo), least)
        if hi is None or hi <= lo:
            return lo * margin
        return float(np.sqrt(lo * float(hi)))
    c, n, g = clean, noisy, generated or clean
    out = {
        'flicker': between(c['flicker']['max'], _dig(n, 'flicker', 'median'), 0.004),
        'drift': between(c['drift']['max'], _dig(n, 'drift', 'median'), 0.006),
        'brightness': between(c['flicker']['brightness_max'], _dig(n, 'flicker', 'brightness_median'), 0.004),
        'identity': between(c['identity']['max'], _dig(n, 'identity', 'median'), 0.01),
        'shift_px': float(g['geometry']['shift_px_p95']) + 2.0,
        # a displaced frame, moved back, lies on the geometry about as well as the baseline's frames do
        'covered': 0.6 * float(g['geometry']['covered_p05']),
        'shift_gain': float(g['geometry']['shift_gain_p95']),
        # half of what the baseline's weaker frames reach, and never above its own worst frame
        'lift_3px': min(0.5 * float(g['geometry']['lift_3px_p05']), float(g['geometry']['lift_3px_min'])),
        'detail_ratio': 0.5 * float(c['drift']['detail_ratio_min']),
        'ghost_share': max(margin * float(c['occlusion']['ghost_share_max']), 0.25),
        'seam_ratio': max(margin * float(c['repair']['seam_ratio_max'] or 0), 3.0),
        'fill_detail_ratio': 0.25,
    }
    if _dig(c, 'surface', 'error_max') is not None:
        # the consistent sequence's worst object against what frames that do not agree (noisy, else painted alone)
        # differ by; `error` has the shading in it (a door turning to the light), so it is reported and not judged
        other = n if _dig(n, 'surface', 'chroma_median') is not None else generated
        out['surface_chroma'] = between(c['surface']['chroma_max'], _dig(other, 'surface', 'chroma_median'), 0.01)
        if c['surface'].get('texture_max') is not None:
            out['surface_texture'] = between(c['surface']['texture_max'], _dig(other, 'surface', 'texture_median'), 0.005)
    if generated is not None and _dig(g, 'geometry', 'lift_3px_p10') is not None:
        # the anchor gate: a candidate must lie on the geometry as nine in ten frames generated alone do
        out['anchor_lift_3px'] = float(g['geometry']['lift_3px_p10'])
        if _dig(g, 'geometry', 'silhouette_p10') is not None:
            out['anchor_silhouette'] = float(g['geometry']['silhouette_p10'])
    out['flicker_block'] = max(between(c['flicker']['block_max'], _dig(n, 'flicker', 'block_median'), 0.01), out['flicker'])
    out['drift_block'] = max(between(c['drift']['block_max'], _dig(n, 'drift', 'block_median'), 0.015), out['drift'])
    return {k: round(v, 5) for k, v in out.items()}


def _dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict) or d.get(k) is None:
            return None
        d = d[k]
    return d


def laplacian(lum):
    p = np.pad(lum, 1, mode='edge')
    return p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:] - 4 * lum


def block_means(values, weight, size):
    """Mean of values over size x size blocks where weight is set, and the share of each block that is."""
    H, W = values.shape
    h, w = H // size, W // size
    v = (values * weight)[:h * size, :w * size].reshape(h, size, w, size).sum(axis=(1, 3))
    n = weight[:h * size, :w * size].reshape(h, size, w, size).sum(axis=(1, 3))
    with np.errstate(invalid='ignore', divide='ignore'):
        return np.where(n > 0, v / n, 0.0), n / (size * size)


def regions(grid, size, shape):
    """Connected groups of blocks set in grid, as pixel boxes."""
    seen = np.zeros_like(grid)
    out = []
    h, w = grid.shape
    for y, x in zip(*np.nonzero(grid)):
        if seen[y, x]:
            continue
        stack, cells = [(y, x)], []
        seen[y, x] = True
        while stack:
            cy, cx = stack.pop()
            cells.append((cy, cx))
            for ny in (cy - 1, cy, cy + 1):
                for nx in (cx - 1, cx, cx + 1):
                    if 0 <= ny < h and 0 <= nx < w and grid[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        ys, xs = zip(*cells)
        out.append({'box': [int(min(xs)) * size, int(min(ys)) * size, min(int(max(xs) + 1) * size, shape[1]), min(int(max(ys) + 1) * size, shape[0])],
                    'blocks': len(cells), 'cells': cells})
    return out


def best_shift(edges, geo, reach):
    """The whole-frame shift (dx, dy) of the picture's edges that puts most of them on the geometry's edges, the share
    of them that then lie there, and the share that do unshifted."""
    total = max(int(edges.sum()), 1)
    best = zero = float((edges & geo).sum()) / total
    at = (0, 0)
    for dy in range(-reach, reach + 1):
        rows = np.roll(edges, dy, axis=0)
        for dx in range(-reach, reach + 1):
            s = float((np.roll(rows, dx, axis=1) & geo).sum()) / total
            if s > best + 1e-9:
                best, at = s, (dx, dy)
    return {'dx': at[0], 'dy': at[1], 'px': round(float(np.hypot(*at)), 2), 'covered': round(best, 4), 'covered_unshifted': round(zero, 4),
            'gain': round(best - zero, 4)}


class Verifier:
    def __init__(self, pkg, engine=None, thresholds=None, span=SPAN):
        self.pkg, self.engine = pkg, engine or Engine(pkg)
        self.T = thresholds
        self.span = span
        self.block = max(8, pkg.width // 40)
        self.characters = sorted(pkg.deforming)

    # ---- measuring ------------------------------------------------------------------------------------------------------
    def measure(self, pictures, holes=None, repaired=None, clay_floor=True, log=None, surface=True):
        """pictures: {frame: H x W x 3}; holes: {frame: bool mask of what had no source}; repaired: {frame: 'model'|'cpu'}.
        Returns {'frames': {f: row}, 'maps': {f: {...}} (arrays, not for the report), 'summary': {...}}."""
        pkg, eng = self.pkg, self.engine
        frames = sorted(pictures)
        holes, repaired = holes or {}, repaired or {}
        rows, maps = {}, {}
        anchor_state, anchor_frame = None, None
        for i, f in enumerate(frames):
            img = pictures[f]
            row = {'frame': f}
            m = maps.setdefault(f, {})
            ids = pkg.ids(f)
            ok = img.shape[:2] == (pkg.height, pkg.width) and bool(np.all(np.isfinite(img)))
            lum = luminance(np.nan_to_num(img)) if img.shape[:2] == (pkg.height, pkg.width) else None
            row['model'] = {'finite': bool(np.all(np.isfinite(img))), 'size': [int(img.shape[1]), int(img.shape[0])],
                            'std': None if lum is None else round(float(lum.std()), 4), 'mean': None if lum is None else round(float(lum.mean()), 4)}
            row['usable'] = bool(ok and lum.std() >= 0.02)
            if not row['usable']:
                anchor_state, anchor_frame = None, None
                rows[f] = row
                continue
            img = np.nan_to_num(img)
            # geometry
            geo = geometry_edges(pkg, f)
            edges = picture_edges(img)
            row['geometry'] = {'lift_3px': edge_lift(img, geo, 3)['lift'], 'lift': edge_lift(img, geo)['lift'],
                               'shift': best_shift(edges, geo, max(6, pkg.width // 64))}
            outlines = silhouettes(pkg, f, self.characters)
            if outlines:                 # each character's outline: the share of it the picture has an edge near
                near = dilate(edges, 3)
                row['geometry']['silhouette'] = {name: round(float((line & near).sum() / line.sum()), 4) for name, line in outlines.items()}
                row['geometry']['silhouette_min'] = min(row['geometry']['silhouette'].values())
            z = pkg.depth(f)
            # detail and colour per object
            lap = np.abs(laplacian(lum))
            objects = {}
            for oid in np.unique(ids):
                sel = ids == oid
                inner = ~dilate(~sel, 2)
                if inner.sum() < 150:
                    continue
                rgb = img[inner].mean(axis=0)
                objects[int(oid)] = {'px': int(sel.sum()), 'detail': float(lap[inner].mean()), 'chroma': (rgb / max(float(rgb.sum()), 1e-6)).tolist(),
                                     'rgb': rgb.tolist()}
            row['objects'] = objects
            m['lap'] = lap
            if i == 0 or frames[i - 1] != f - 1 or not row['usable'] or not rows[f - 1]['usable']:
                anchor_state, anchor_frame = None, None       # nothing to compare with: the temporal checks start again
                rows[f] = row
                continue
            p = f - 1
            prev = np.nan_to_num(pictures[p])
            state = eng.step(eng.start(p, 0), f)
            both = np.concatenate([prev, pkg.clay(p)], axis=2) if clay_floor else prev
            carried = eng.render(state, {0: (p, both)})
            trusted = (state.conf >= HIGH) & np.isfinite(carried[:, :, 0])
            err = np.abs(img - np.nan_to_num(carried[:, :, :3])).mean(axis=2)
            signed = lum - luminance(np.nan_to_num(carried[:, :, :3]))
            n = max(int(trusted.sum()), 1)
            fl = {'error': float(err[trusted].mean()) if trusted.any() else 0.0, 'p95': float(np.quantile(err[trusted], 0.95)) if trusted.any() else 0.0,
                  'brightness': float(signed[trusted].mean()) if trusted.any() else 0.0, 'trusted': round(n / trusted.size, 4),
                  'uncompensated': float(np.abs(img - prev).mean())}
            if clay_floor:
                clay_err = np.abs(pkg.clay(f) - np.nan_to_num(carried[:, :, 3:])).mean(axis=2)
                fl['clay_error'] = float(clay_err[trusted].mean()) if trusted.any() else 0.0
            bm, bs = block_means(err, trusted, self.block)
            if (bs >= 0.5).any():
                fl['block_max'], fl['block_median'] = float(bm[bs >= 0.5].max()), float(np.median(bm[bs >= 0.5]))
            row['flicker'] = {k: round(v, 5) for k, v in fl.items()}
            m.update(err=err, trusted=trusted, signed=signed, carried=carried[:, :, :3])
            # occlusion: new here, another object than a frame ago at the same pixel, and the picture did not change
            new = (state.conf < MEDIUM) & (ids != pkg.ids(p))
            ghost = np.zeros_like(new)
            if new.sum() >= 30:
                same = np.abs(img - prev).mean(axis=2)
                expected = np.zeros(new.shape, dtype='float32')
                for oid in np.unique(ids[new]):
                    o = objects.get(int(oid))
                    if o is None:
                        continue
                    sel = new & (ids == oid)
                    expected[sel] = np.abs(prev[sel] - np.array(o['rgb'], dtype='float32')).mean(axis=1)
                ghost = new & (expected > 0.12) & (same < 0.35 * expected)
                judged = new & (expected > 0.12)
                row['occlusion'] = {'new_px': int(new.sum()), 'judged_px': int(judged.sum()), 'ghost_px': int(ghost.sum()),
                                    'ghost_share': round(float(ghost.sum() / max(judged.sum(), 1)), 4) if judged.sum() >= 30 else 0.0}
            else:
                row['occlusion'] = {'new_px': int(new.sum()), 'judged_px': 0, 'ghost_px': 0, 'ghost_share': 0.0}
            m['ghost'] = ghost
            fin = np.isfinite(z)
            zj = np.zeros(z.shape, dtype=bool)
            with np.errstate(invalid='ignore'):
                zj[1:, :] |= fin[1:, :] & fin[:-1, :] & (np.abs(z[1:, :] - z[:-1, :]) > 0.02 * np.minimum(z[1:, :], z[:-1, :]))
                zj[:, 1:] |= fin[:, 1:] & fin[:, :-1] & (np.abs(z[:, 1:] - z[:, :-1]) > 0.02 * np.minimum(z[:, 1:], z[:, :-1]))
            row['occlusion']['edge_recall_3px'] = round(float((zj & dilate(edges, 3)).sum() / max(zj.sum(), 1)), 4)
            # drift over a span: a chain from the span's first frame
            if anchor_state is None or f - anchor_frame > self.span:
                anchor_state, anchor_frame = eng.start(p, 0), p
            anchor_state = eng.step(anchor_state, f)
            if f - anchor_frame == self.span or i == len(frames) - 1:
                far = eng.render(anchor_state, {0: (anchor_frame, np.nan_to_num(pictures[anchor_frame]))})
                t2 = (anchor_state.conf >= HIGH) & np.isfinite(far[:, :, 0])
                e2 = np.abs(img - np.nan_to_num(far)).mean(axis=2)
                lap_far = np.abs(laplacian(luminance(np.nan_to_num(far))))
                row['drift'] = {'from': anchor_frame, 'frames': f - anchor_frame, 'error': round(float(e2[t2].mean()) if t2.any() else 0.0, 5),
                                'trusted': round(float(t2.mean()), 4),
                                'detail_ratio': round(float(lap[t2].mean() / max(float(lap_far[t2].mean()), 1e-6)), 4) if t2.any() else 1.0}
                bm, bs = block_means(e2, t2, self.block)
                if (bs >= 0.5).any():
                    row['drift'].update(block_max=round(float(bm[bs >= 0.5].max()), 5), block_median=round(float(np.median(bm[bs >= 0.5])), 5))
                m.update(drift_err=e2, drift_trusted=t2, drift_carried=far)
            # repaired regions
            hole = holes.get(f)
            if hole is not None and hole.any():
                row['repair'] = self._repair(img, lum, lap, ids, hole, repaired.get(f))
                m['hole'] = hole
            rows[f] = row
            if log and i % 12 == 0:
                log(f'verify: frame {f}')
        memory = None
        if surface and pkg.canon_objects:
            usable = {f: np.nan_to_num(pictures[f]) for f in frames if rows[f]['usable']}
            per, memory = surface_consistency(pkg, usable, log)
            for f, objects in per.items():
                rows[f]['surface'] = objects
        return {'frames': rows, 'maps': maps, 'memory': memory, 'summary': self.summary(rows)}

    def _repair(self, img, lum, lap, ids, hole, how):
        inside = hole & ~dilate(~hole, 1)
        ring_in = hole & dilate(~hole, 2)
        ring_out = ~hole & dilate(hole, 2)
        g = sobel(lum)
        seam = float(g[ring_in | ring_out].mean() / max(float(np.median(g[~hole])) if (~hole).any() else 1e-3, 1e-3)) if (ring_in | ring_out).any() else 0.0
        thick = ~dilate(~hole, 2)
        detail = None
        if thick.sum() >= 40:
            ratios = []
            for oid in np.unique(ids[thick]):
                a, b = thick & (ids == oid), ~dilate(hole, 2) & (ids == oid)
                if a.sum() >= 40 and b.sum() >= 150:
                    ratios.append((float(a.sum()), float(lap[a].mean() / max(lap[b].mean(), 1e-5))))
            if ratios:
                detail = sum(w * r for w, r in ratios) / sum(w for w, _ in ratios)
        return {'how': how, 'hole_share': round(float(hole.mean()), 5), 'thick_px': int(thick.sum()), 'seam_ratio': round(seam, 3),
                'detail_ratio': None if detail is None else round(detail, 3), 'inside_px': int(inside.sum())}

    def summary(self, rows):
        def col(*keys):
            return np.array([v for v in (_dig(r, *keys) for r in rows.values()) if v is not None], dtype='float64')

        def stat(a, fn, default=0.0):
            return round(float(fn(a)), 5) if a.size else default
        fl, br, dr = col('flicker', 'error'), np.abs(col('flicker', 'brightness')), col('drift', 'error')
        ids = sorted({o for r in rows.values() for o in r.get('objects', {})})
        identity = {}
        for oid in ids:
            seen = [(f, r['objects'][oid]) for f, r in rows.items() if oid in r.get('objects', {})]
            if len(seen) < 3:
                continue
            chroma = np.array([o['chroma'] for _, o in seen])
            med = np.median(chroma, axis=0)
            d = np.abs(chroma - med).sum(axis=1)
            name = self.pkg.names.get(oid, str(oid))
            if oid in self.characters:
                identity[name] = {'max': round(float(d.max()), 5), 'median': round(float(np.median(d)), 5), 'frame_of_max': int(seen[int(d.argmax())][0]),
                                  'frames': len(seen), 'reference_chroma': [round(float(x), 4) for x in med]}
        lift, shift = col('geometry', 'lift_3px'), col('geometry', 'shift', 'px')
        sil = col('geometry', 'silhouette_min')
        surface = {}
        for name in sorted({n for r in rows.values() for n in r.get('surface', {})}):
            seen = [(f, r['surface'][name]) for f, r in rows.items() if name in r.get('surface', {})]
            o = {'character': self.pkg.objects.get(name, {}).get('id') in self.characters, 'frames': len(seen)}
            for k in ('error', 'texture', 'palette', 'chroma'):
                got = [(v[k], f) for f, v in seen if k in v]
                if got:
                    o[f'{k}_max'], o[f'{k}_frame'] = round(max(got)[0], 5), int(max(got)[1])
                    o[f'{k}_median'] = round(float(np.median([v for v, _ in got])), 5)
            surface[name] = o
        people = [o for o in surface.values() if o['character']] or list(surface.values())

        def over(objects, key, fn):
            got = [o[key] for o in objects if key in o]
            return round(float(fn(got)), 5) if got else None
        return {
            'frames': len(rows),
            'geometry': {'lift_3px_median': stat(lift, np.median), 'lift_3px_min': stat(lift, np.min), 'lift_3px_p05': stat(lift, lambda a: np.quantile(a, 0.05)), 'lift_median': stat(col('geometry', 'lift'), np.median),
                         'lift_3px_p10': stat(lift, lambda a: np.quantile(a, 0.10)), 'silhouette_p10': stat(sil, lambda a: np.quantile(a, 0.10), None),
                         'silhouette_median': stat(sil, np.median, None),
                         'shift_px_max': stat(shift, np.max), 'shift_px_p95': stat(shift, lambda a: np.quantile(a, 0.95)),
                         'covered_p05': stat(col('geometry', 'shift', 'covered_unshifted'), lambda a: np.quantile(a, 0.05)),
                         'shift_gain_p95': stat(col('geometry', 'shift', 'gain'), lambda a: np.quantile(a, 0.95))},
            'flicker': {'median': stat(fl, np.median), 'p95': stat(fl, lambda a: np.quantile(a, 0.95)), 'max': stat(fl, np.max),
                        'uncompensated_median': stat(col('flicker', 'uncompensated'), np.median), 'clay_median': stat(col('flicker', 'clay_error'), np.median),
                        'clay_max': stat(col('flicker', 'clay_error'), np.max), 'brightness_max': stat(br, np.max), 'brightness_median': stat(br, np.median),
                        'block_max': stat(col('flicker', 'block_max'), np.max), 'block_median': stat(col('flicker', 'block_median'), np.median)},
            'drift': {'span': self.span, 'median': stat(dr, np.median), 'max': stat(dr, np.max),
                      'block_max': stat(col('drift', 'block_max'), np.max), 'block_median': stat(col('drift', 'block_median'), np.median),
                      'detail_ratio_min': stat(col('drift', 'detail_ratio'), np.min, 1.0)},
            'identity': {'objects': identity, 'max': max((v['max'] for v in identity.values()), default=0.0),
                         'median': float(np.median([v['median'] for v in identity.values()])) if identity else 0.0,
                         'face': 'not measured: no face model is installed; identity here is the stability of each character object\'s colour'},
            # against the surface as first seen; the character rows are the identity (without characters: every object)
            'surface': {'objects': surface, 'error_max': over(surface.values(), 'error_max', max), 'error_median': over(surface.values(), 'error_median', np.median),
                        'texture_max': over(surface.values(), 'texture_max', max), 'texture_median': over(surface.values(), 'texture_median', np.median),
                        'chroma_max': over(people, 'chroma_max', max), 'chroma_median': over(people, 'chroma_median', np.median),
                        'measured': bool(surface)},
            'occlusion': {'ghost_share_max': stat(col('occlusion', 'ghost_share'), np.max), 'edge_recall_3px_median': stat(col('occlusion', 'edge_recall_3px'), np.median)},
            'repair': {'frames': int(sum(1 for r in rows.values() if 'repair' in r)), 'seam_ratio_max': stat(col('repair', 'seam_ratio'), np.max, None),
                       'detail_ratio_min': stat(col('repair', 'detail_ratio'), np.min, None)},
            'model': {'unusable_frames': [f for f, r in rows.items() if not r['usable']]},
        }

    # ---- judging --------------------------------------------------------------------------------------------------------
    def findings(self, measured, pictures, anchors=()):
        if not self.T:
            raise ValueError('the verifier has no thresholds: measure a baseline first (thresholds_from) or give baseline.json')
        T, rows, maps = self.T, measured['frames'], measured['maps']
        out = []
        whole = [0, 0, self.pkg.width, self.pkg.height]

        area = self.pkg.width * self.pkg.height

        def add(kind, f, box, metric, value, threshold, detail='', **extra):
            box = [int(v) for v in box]
            scope = extra.pop('scope', None) or ('frame' if (box[2] - box[0]) * (box[3] - box[1]) > 0.25 * area else 'region')
            out.append({'kind': kind, 'frame': int(f), 'box': box, 'scope': scope, 'metric': metric, 'value': round(float(value), 5),
                        'threshold': round(float(threshold), 5), 'detail': detail, 'suggestion': SUGGEST[kind],
                        'repair': REPAIR.get(kind) if scope == 'region' and 'cause' not in extra else None,
                        'repairable': kind in REPAIR and scope == 'region' and 'cause' not in extra, 'anchor': f in set(anchors), **extra})
        summary = measured['summary']
        broken = {}
        for f, r in rows.items():
            if not r['usable']:
                add('MODEL_FAILURE', f, whole, 'luminance_std', r['model']['std'] or 0, 0.02, f'not a picture: {r["model"]}')
                broken[f] = 'MODEL_FAILURE'
                continue
            g = r['geometry']
            # displaced: further than the baseline's frames are, gaining more from the move than they do, and then on the geometry as they are
            if g['shift']['px'] > T['shift_px'] and g['shift']['gain'] > T['shift_gain'] and g['shift']['covered'] >= T['covered']:
                add('CAMERA_MISMATCH', f, whole, 'shift_px', g['shift']['px'], T['shift_px'],
                    f'the picture lines up with the geometry when moved by ({g["shift"]["dx"]}, {g["shift"]["dy"]}) px')
                broken[f] = 'CAMERA_MISMATCH'
            elif g['lift_3px'] < T['lift_3px']:
                add('GEOMETRY_MISMATCH', f, whole, 'lift_3px', g['lift_3px'], T['lift_3px'], 'the picture\'s edges do not follow the geometry\'s')
                broken[f] = 'GEOMETRY_MISMATCH'
        for f, r in rows.items():
            if not r['usable']:
                continue
            # a frame that is wrong as a whole also differs from its neighbours: that is named as the cause, not as a second fault
            cause = {'cause': f'{broken[f]} at frame {f}'} if f in broken else {'cause': f'{broken[f - 1]} at frame {f - 1}'} if f - 1 in broken else {}
            m = maps.get(f, {})
            hole = m.get('hole')
            if 'flicker' in r:
                err, trusted = m['err'], m['trusted']
                mean, share = block_means(err, trusted, self.block)
                hot = (mean > T['flicker_block']) & (share >= 0.5)
                frame_bad = r['flicker']['error'] > T['flicker'] or abs(r['flicker']['brightness']) > T['brightness']
                found = regions(hot, self.block, err.shape)
                if frame_bad and (hot.mean() > 0.4 or not found):
                    kind = 'brightness' if abs(r['flicker']['brightness']) > 0.6 * r['flicker']['error'] else 'picture'
                    add('TEMPORAL_FLICKER', f, whole, 'flicker', r['flicker']['error'], T['flicker'],
                        f'the whole frame changes against the frame before it ({kind}; uncompensated {r["flicker"]["uncompensated"]:.4f})', scope='frame', **cause)
                else:
                    for reg in found:
                        x0, y0, x1, y1 = reg['box']
                        value = float(np.mean([mean[c] for c in reg['cells']]))
                        in_hole = hole is not None and hole[y0:y1, x0:x1].mean() > 0.15
                        prev_hole = maps.get(f - 1, {}).get('hole')
                        in_hole = in_hole or (prev_hole is not None and prev_hole[y0:y1, x0:x1].mean() > 0.15)
                        add('INPAINT_FAILURE' if in_hole else 'TEMPORAL_FLICKER', f, reg['box'], 'flicker_block', value, T['flicker_block'],
                            'a repaired region changes against the frame before it' if in_hole else 'this region changes against the frame before it',
                            blocks=reg['blocks'], **cause)
            if 'drift' in r and r['drift']['frames'] >= 2 and not any(k in broken for k in range(r['drift']['from'], f + 1)):
                d = r['drift']
                span = range(d['from'] + 1, f + 1)
                steps_ok = all(rows[k].get('flicker', {}).get('error', 0) <= T['flicker'] for k in span if k in rows)
                mean, share = block_means(m['drift_err'], m['drift_trusted'], self.block)
                hot = (mean > T['drift_block']) & (share >= 0.5)
                if d['detail_ratio'] < T['detail_ratio']:
                    add('TEXTURE_DRIFT', f, whole, 'detail_ratio', d['detail_ratio'], T['detail_ratio'],
                        f'frame {f} has lost detail against frame {d["from"]} carried here (blur building up)', span=[d['from'], f])
                if d['error'] > T['drift'] and steps_ok:
                    add('TEXTURE_DRIFT', f, whole if hot.mean() > 0.4 else _union([reg['box'] for reg in regions(hot, self.block, m['drift_err'].shape)], whole),
                        'drift', d['error'], T['drift'], f'frames {d["from"]}..{f} each follow the one before, yet frame {f} no longer matches frame {d["from"]}',
                        span=[d['from'], f], scope='frame')
            if r.get('occlusion', {}).get('ghost_share', 0) > T['ghost_share'] and r['occlusion']['ghost_px'] >= 40 and not cause:
                ys, xs = np.nonzero(m['ghost'])
                add('OCCLUSION_ERROR', f, [xs.min(), ys.min(), xs.max() + 1, ys.max() + 1], 'ghost_share', r['occlusion']['ghost_share'], T['ghost_share'],
                    'what was uncovered still shows what stood in front of it', scope='region')
            rep = r.get('repair')
            if rep and hole is not None:
                ys, xs = np.nonzero(hole)
                box = [xs.min(), ys.min(), xs.max() + 1, ys.max() + 1]
                if rep['seam_ratio'] > T['seam_ratio'] and rep['inside_px'] >= 40:
                    add('INPAINT_FAILURE', f, box, 'seam_ratio', rep['seam_ratio'], T['seam_ratio'], 'an edge runs around the repaired region', scope='region')
                elif rep['detail_ratio'] is not None and rep['detail_ratio'] < T['fill_detail_ratio']:
                    add('INPAINT_FAILURE', f, box, 'detail_ratio', rep['detail_ratio'], T['fill_detail_ratio'],
                        f'the repaired region is smooth where the same object has texture ({rep["how"] or "filled"})', scope='region')
        for name, o in summary['identity']['objects'].items():
            if o['max'] > T['identity']:
                add('IDENTITY_DRIFT', o['frame_of_max'], whole, 'chroma_drift', o['max'], T['identity'], f'{name} changes colour over the shot', object=name)
        for name, o in summary['surface']['objects'].items():
            def box_of(f):
                ys, xs = np.nonzero(self.pkg.ids(f) == self.pkg.objects[name]['id'])
                return [xs.min(), ys.min(), xs.max() + 1, ys.max() + 1] if xs.size else whole
            def surface(kind, key, metric, detail):
                t = T.get(metric)
                if t is None or o.get(f'{key}_max', 0) <= t:
                    return
                value = lambda f: rows[f]['surface'][name][key]
                bad = [f for f, r in rows.items() if r.get('surface', {}).get(name, {}).get(key, 0) > t]
                own = [f for f in bad if f not in broken]
                if own:
                    f = max(own, key=value)
                    add(kind, f, box_of(f), metric, value(f), t, detail, object=name, scope='object', frames=own)
                else:           # only in frames that are wrong as a whole: that is the cause, not a second fault
                    f = max(bad, key=value)
                    add(kind, f, box_of(f), metric, value(f), t, detail, object=name, scope='object', frames=bad, cause=f'{broken[f]} at frame {f}')
            if o['character']:
                surface('IDENTITY_DRIFT', 'chroma', 'surface_chroma', f'{name} does not have the colours its surface had when the shot first showed it')
            surface('TEXTURE_DRIFT', 'texture', 'surface_texture', f'the surface of {name} does not have the texture it had when the shot first showed it')
        return out

    def evidence(self, finding, measured, pictures, path):
        """The frame, what it was compared with, and the error (brighter = worse), side by side, the box drawn."""
        f = finding['frame']
        os.makedirs(os.path.dirname(path), exist_ok=True)
        m = measured['maps'].get(f, {})
        img = np.nan_to_num(pictures[f]).astype('float32')
        if img.shape[:2] != (self.pkg.height, self.pkg.width):
            write(path, np.clip(img[:, :, :3], 0, 1))
            return path
        if finding['metric'] in ('surface_texture', 'surface_chroma') and measured.get('memory') is not None:
            seen, used = measured['memory'].recall(f)                # the surface as the shot first showed it
            ref = np.where(used[:, :, None] > 0, np.nan_to_num(seen), 0.5)
            heat = np.repeat(np.clip(np.where(used > 0, np.abs(img - ref).mean(axis=2), 0) * 4, 0, 1)[:, :, None], 3, axis=2)
        elif finding['kind'] in WHOLE:
            geo = geometry_edges(self.pkg, f)
            ref = self.pkg.clay(f)
            heat = np.stack([geo, picture_edges(img), np.zeros_like(geo)], axis=-1).astype('float32')
        elif finding['kind'] == 'TEXTURE_DRIFT' and 'drift_err' in m:
            ref, heat = np.nan_to_num(m['drift_carried']), np.repeat(np.clip(m['drift_err'] * 6, 0, 1)[:, :, None], 3, axis=2)
        elif finding['kind'] == 'OCCLUSION_ERROR' and 'ghost' in m:
            ref, heat = np.nan_to_num(pictures[f - 1]), np.repeat(m['ghost'].astype('float32')[:, :, None], 3, axis=2)
        elif 'err' in m:
            ref, heat = np.nan_to_num(m['carried']), np.repeat(np.clip(m['err'] * 6, 0, 1)[:, :, None], 3, axis=2)
        else:
            ref, heat = self.pkg.clay(f), np.zeros_like(img)
        panels = [img.copy(), ref.astype('float32').copy(), heat.astype('float32').copy()]
        x0, y0, x1, y1 = finding['box']
        for p in panels:
            p[y0:y1, [x0, max(x1 - 1, x0)]] = (1.0, 0.2, 0.2)
            p[[y0, max(y1 - 1, y0)], x0:x1] = (1.0, 0.2, 0.2)
        write(path, np.clip(np.concatenate(panels, axis=1), 0, 1))
        return path


def _union(boxes, default):
    if not boxes:
        return default
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def verify_pictures(pkg, pictures, out_dir, thresholds=None, engine=None, holes=None, repaired=None, anchors=(), label='', evidence_per_kind=6, log=None):
    """Measure, judge, write out_dir/report.json and the evidence pictures. Returns the report (without arrays)."""
    os.makedirs(out_dir, exist_ok=True)
    T = thresholds if thresholds is not None else load_thresholds()
    v = Verifier(pkg, engine, T)
    measured = v.measure(pictures, holes, repaired, log=log)
    report = {'schema': 'opencode.frame-verify/1', 'label': label, 'package': pkg.root, 'size': [pkg.width, pkg.height], 'frames': sorted(pictures),
              'anchors': list(anchors), 'thresholds': T, 'summary': measured['summary'], 'per_frame': measured['frames']}
    if T:
        found = v.findings(measured, pictures, anchors)
        shown = {}
        for finding in sorted(found, key=lambda x: -(x['value'] / max(x['threshold'], 1e-9) if x['metric'] not in ('lift_3px', 'detail_ratio', 'luminance_std')
                                                     else x['threshold'] / max(x['value'], 1e-9))):
            k = finding['kind']
            if shown.get(k, 0) < evidence_per_kind:
                shown[k] = shown.get(k, 0) + 1
                finding['evidence'] = v.evidence(finding, measured, pictures, os.path.join(out_dir, 'evidence', f'{k.lower()}-f{finding["frame"]:04d}-{shown[k]}.png'))
        report['findings'] = found
        report['counts'] = {k: sum(1 for x in found if x['kind'] == k) for k in KINDS}
        report['frames_with_findings'] = sorted({x['frame'] for x in found})
    else:
        report['findings'], report['counts'] = [], None
        report['note'] = 'measured only: no thresholds were given, nothing was judged'
    path = os.path.join(out_dir, 'report.json')
    json.dump(report, open(path, 'w'), indent=1, ensure_ascii=False, default=str)
    report['path'] = path
    return report


def verify_sequence(renderer, seq, mode='', anchors=None, previous=None, round=0, thresholds=None, extra=None):
    """The renderer's finished frames, with the holes its intervals recorded."""
    pictures = {f: read(p, 3) for f, p in seq.items()}
    holes, repaired = {}, {}
    for e in renderer.ledger.entries.values():
        if e.get('step') != 'interval' or e.get('status') != 'done':
            continue
        used = all(os.path.exists(p) for p in e['frames'].values())
        if not used:
            continue
        body = json.load(open(e['files'][0]['path']))
        if any(seq.get(int(f)) and not _same(seq[int(f)], p) for f, p in e['frames'].items()) and round == 0:
            continue                      # an interval of an earlier plan, not the frames being verified
        for f, p in e['frames'].items():
            h = read(os.path.join(os.path.dirname(os.path.dirname(p)), 'holes', os.path.basename(p)), 1)
            holes[int(f)] = h[:, :, 0] > 0.5 if h.ndim == 3 else h > 0.5
        for row in body['rows']:
            if row.get('repair'):
                repaired[row['frame']] = row['repair']
    out = os.path.join(renderer.dir, 'verify' if round == 0 else f'verify-round{round}')
    report = verify_pictures(renderer.pkg, pictures, out, thresholds, renderer.engine, holes, repaired, anchors or (), label=f'mode {mode}', log=renderer.log)
    if previous is not None:
        report.update(extra or {})
        report['before'] = {'path': previous.get('path'), 'counts': previous.get('counts')}
        json.dump({k: v for k, v in report.items() if k != 'path'}, open(report['path'], 'w'), indent=1, ensure_ascii=False, default=str)
    return report


def _same(a, b):
    try:
        return os.path.getsize(a) == os.path.getsize(b) and open(a, 'rb').read() == open(b, 'rb').read()
    except OSError:
        return False
