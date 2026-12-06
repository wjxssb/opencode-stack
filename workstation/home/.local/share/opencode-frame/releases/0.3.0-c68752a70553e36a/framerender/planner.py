"""Adaptive Keyframe Planner (2026-11-09, the user: "不要固定每 8 帧生成一次而不考虑画面内容"): which frames of a shot
the image model must generate (anchors), from what the geometry says about every frame, and what that costs.

analyse(engine)   per frame, from the package alone: the camera's motion (pixels, degrees), the fastest-turning part of
                  any object or rig (degrees), the pixels with no history (uncovered, or come into the frame), the
                  occlusion change, objects entering or leaving, a change of light seen in the clay, and the trust left
                  after one link.
plan(...)         anchors placed so that, between two of them, the chains carried from both ends (the propagation
                  itself, run at the planning size) keep at least `min_high` of every frame trusted and leave at most
                  `max_hole` without a source; an interval is never longer than `max_interval`; a frame that is mostly
                  new (a cut) or lit differently is an anchor itself. The V100 budget caps the anchors: removing those
                  whose loss costs the least repair area, and the plan says what the cap costs.
fixed(...)        the same evaluation for anchors every N frames: the baseline the adaptive plan is compared with
                  (it is not assumed to be worse).

The presets' floors are the user's quality target; their starting values come from the measured walk shot (see the
report), and every plan records the numbers its decisions came from.
"""
import json

import numpy as np

from .reproject import DISOCCLUDED, DEPTH_CONFLICT, Engine, HIGH, MEDIUM, OUT_OF_FRAME

PRESETS = {
    'fast': {'max_interval': 24, 'min_high': 0.80, 'max_hole': 0.025},
    'balanced': {'max_interval': 16, 'min_high': 0.90, 'max_hole': 0.010},
    'quality': {'max_interval': 12, 'min_high': 0.95, 'max_hole': 0.004},
}
# From the walk shot's baseline at 640x360 (evidence/frame-p3): anchors every 24, 12, 8, 6 frames leave at most 2.5 %,
# 1.6 %, 0.74 %, 0.40 % of a frame without a source. With looser floors the hole floor never bound and the plan was
# "every max_interval frames"; these let the content decide where the walk needs an anchor sooner.
CUT = 0.5          # a frame more than half new has nothing to carry: it is an anchor
LIGHT = 0.08       # mean clay change, after following the motion, that counts as a change of light
REPAIR_AREA = 0.002  # a frame whose holes cover more than this share of it needs a repair call


def settings(preset='balanced', **custom):
    """The floors of a preset, or of 'custom' (all three given), with any of them overridden."""
    if preset == 'custom':
        missing = [k for k in PRESETS['balanced'] if k not in custom]
        if missing:
            raise ValueError(f'custom needs {", ".join(missing)}')
        base = {}
    elif preset in PRESETS:
        base = dict(PRESETS[preset])
    else:
        raise ValueError(f'preset is one of {", ".join([*PRESETS, "custom"])}')
    base.update({k: v for k, v in custom.items() if v is not None})
    base['max_interval'] = int(base['max_interval'])
    if base['max_interval'] < 1:
        raise ValueError('max_interval must be at least 1')
    return base


def _angle(a, b):
    """The rotation between two 4x4 world matrices, in degrees (scale removed)."""
    ra, rb = np.array(a, dtype='float64')[:3, :3], np.array(b, dtype='float64')[:3, :3]
    ra = ra / np.maximum(np.linalg.norm(ra, axis=0), 1e-12)
    rb = rb / np.maximum(np.linalg.norm(rb, axis=0), 1e-12)
    c = (np.trace(ra.T @ rb) - 1) / 2
    return float(np.degrees(np.arccos(np.clip(c, -1, 1))))


def analyse(engine):
    """One record per frame after the first: what changed since the previous frame."""
    pkg = engine.pkg
    out = []
    for t in pkg.frames[1:]:
        s = t - 1
        link = engine.link(t, s)
        ids_t, ids_s = pkg.ids(t), pkg.ids(s)
        static = np.isin(ids_t, sorted(pkg.object_static(t, s))) & np.isfinite(pkg.depth(t))
        cam_flow, _ = engine.camera_flow(t, s)
        mag = np.linalg.norm(cam_flow, axis=-1)[static]
        turning = {}
        for name, rec in pkg.animation[t].items():
            prev = pkg.animation[s].get(name)
            if not prev:
                continue
            angles = [_angle(prev['matrix_world'], rec['matrix_world'])]
            for bone, b in (rec.get('pose_bones') or {}).items():
                pb = (prev.get('pose_bones') or {}).get(bone)
                if pb:
                    angles.append(_angle(pb['matrix_world'], b['matrix_world']))
            turning[name] = max(angles)
        cam_name = next((n for n, o in pkg.objects.items() if o.get('type') == 'CAMERA'), None)
        turning.pop(cam_name, None)
        seen_t, seen_s = set(np.unique(ids_t).tolist()) - {0}, set(np.unique(ids_s).tolist()) - {0}
        # a change of light: the clay of t against the clay of s carried along the trusted links
        clay_t, clay_s = pkg.clay(t), pkg.clay(s)
        carried = link.gather(clay_s)
        trusted = (link.conf >= HIGH) & np.isfinite(carried[:, :, 0])
        light = float(np.abs(clay_t - carried)[trusted].mean()) if trusted.any() else None
        fastest = max(turning.items(), key=lambda kv: kv[1]) if turning else (None, 0.0)
        out.append({
            'frame': t,
            'camera_px': round(float(np.median(mag)), 3) if mag.size else 0.0,
            'camera_deg': round(_angle(np.linalg.inv(pkg.w2c(s)), np.linalg.inv(pkg.w2c(t))), 3),
            'turning_deg': round(fastest[1], 3), 'turning_part': fastest[0],
            'new_area': round(float(np.isin(link.reason, [DISOCCLUDED, OUT_OF_FRAME]).mean()), 5),
            'occlusion_change': round(float((link.reason == DEPTH_CONFLICT).mean() + (ids_t != ids_s).mean() / 2), 5),
            'objects_entered': sorted(pkg.names[i] for i in seen_t - seen_s if i in pkg.names),
            'objects_left': sorted(pkg.names[i] for i in seen_s - seen_t if i in pkg.names),
            'light_change': None if light is None else round(light, 5),
            'trusted_after_one_link': round(float((link.conf >= HIGH).mean()), 4),
        })
    return out


class Evaluator:
    """Bidirectional chains over candidate intervals. Each chain is carried once, as far as asked: its last state (to go
    on) and the confidence of every frame it reached (all an evaluation needs) are kept."""

    def __init__(self, engine):
        self.engine = engine
        self.chains = {}
        self.evaluations = 0

    def _chain(self, anchor, until, source):
        last, confs = self.chains.setdefault((anchor, source), [self.engine.start(anchor, source), {}])
        step = 1 if until >= anchor else -1
        while (last.frame - until) * step < 0:
            last = self.engine.step(last, last.frame + step)
            confs[last.frame] = last.conf
        self.chains[(anchor, source)][0] = last
        return confs

    def _fwd(self, a, upto):
        return self._chain(a, upto, 0)

    def _bwd(self, b, downto):
        return self._chain(b, downto, 1)

    def interval(self, a, b):
        """Per frame strictly between anchors a and b: the share trusted (by either chain), without a source (by
        neither), and where both chains are trusted."""
        self.evaluations += 1
        frames = list(range(a + 1, b))
        if not frames:
            return {'a': a, 'b': b, 'frames': [], 'min_high': 1.0, 'max_hole': 0.0, 'hole_area': 0.0, 'repair_frames': 0}
        fwd, bwd = self._fwd(a, b - 1), self._bwd(b, a + 1)
        rows = []
        for m in frames:
            cf, cb = fwd[m], bwd[m]
            best = np.maximum(cf, cb)
            rows.append({'frame': m, 'high': round(float((best >= HIGH).mean()), 4), 'hole': round(float((best < MEDIUM).mean()), 5),
                         'both': round(float(((cf >= HIGH) & (cb >= HIGH)).mean()), 4)})
        holes = [r['hole'] for r in rows]
        return {'a': a, 'b': b, 'frames': rows, 'min_high': min(r['high'] for r in rows), 'max_hole': max(holes),
                'hole_area': round(float(sum(holes)), 5), 'repair_frames': sum(1 for h in holes if h > REPAIR_AREA)}

    def passes(self, a, b, floors):
        r = self.interval(a, b)
        return r['min_high'] >= floors['min_high'] and r['max_hole'] <= floors['max_hole'], r


def forced(analysis):
    """Frames that must be anchors whatever the floors: mostly new (a cut), or lit differently, with the reason."""
    out = {}
    lights = [r['light_change'] for r in analysis if r['light_change'] is not None]
    typical = float(np.median(lights)) if lights else 0.0
    for r in analysis:
        if r['new_area'] > CUT:
            out[r['frame']] = f'cut: {r["new_area"]:.0%} of the frame is new'
        elif r['light_change'] is not None and r['light_change'] > max(LIGHT, 3 * typical):
            out[r['frame']] = f'light: clay changes {r["light_change"]:.3f} after following the motion (typical {typical:.3f})'
    return out


def plan(package, preset='balanced', plan_scale=None, max_anchors=None, seconds_per_anchor=None, seconds_per_repair=None,
         unreliable=(), **custom):
    """The adaptive plan for a Package (already at the planning size, or rescaled with plan_scale)."""
    from .package import Package
    pkg = package if plan_scale is None else Package(package.root if hasattr(package, 'root') else package, scale=plan_scale)
    engine = Engine(pkg, unreliable=unreliable)
    floors = settings(preset, **custom)
    analysis = analyse(engine)
    must = forced(analysis)
    ev = Evaluator(engine)
    frames = pkg.frames
    anchors, why, intervals = [frames[0]], {frames[0]: 'first frame'}, []
    a = frames[0]
    while a < frames[-1]:
        limit = min(a + floors['max_interval'], frames[-1])
        cut = next((f for f in sorted(must) if a < f <= limit), None)
        if cut is not None:
            limit = cut
        ok, report = ev.passes(a, limit, floors)
        if ok:
            b = limit
            if cut == b:
                why[b] = must[b]
            elif b == frames[-1]:
                why[b] = 'last frame'
            else:
                why[b] = f'longest interval ({floors["max_interval"]} frames) reached'
        else:
            lo, hi, best = a + 1, limit - 1, (a + 1, ev.interval(a, a + 1))
            while lo <= hi:
                mid = (lo + hi) // 2
                ok_mid, r_mid = ev.passes(a, mid, floors)
                if ok_mid:
                    best, lo = (mid, r_mid), mid + 1
                else:
                    hi = mid - 1
            b, report = best
            worst = min(report['frames'], key=lambda r: r['high']) if report['frames'] else None
            bad = ev.interval(a, b + 1)
            low = min(bad['frames'], key=lambda r: r['high'])
            why[b] = (f'one frame further, frame {low["frame"]} would keep {low["high"]:.1%} trusted and {bad["max_hole"]:.2%} without a source '
                      f'(floors {floors["min_high"]:.0%}, {floors["max_hole"]:.1%})') + (f'; frame {worst["frame"]} keeps {worst["high"]:.1%}' if worst else '')
        anchors.append(b)
        intervals.append(report)
        a = b
    result = {'schema': 'opencode.frame-plan/1', 'package': pkg.root, 'plan_size': [pkg.width, pkg.height], 'preset': preset,
              'floors': floors, 'forced': must, 'anchors': anchors, 'why': {str(k): v for k, v in why.items()}, 'intervals': intervals}
    if max_anchors is not None and len(anchors) > max_anchors:
        result['uncapped_anchors'] = list(anchors)
        anchors, intervals, dropped = cap(ev, anchors, intervals, max_anchors, must)
        result.update(anchors=anchors, intervals=intervals, dropped_for_budget=dropped)
        result['why'] = {str(k): why.get(k, 'kept under the budget') for k in anchors}
    result['analysis'] = analysis
    result['cost'] = cost(anchors, intervals, seconds_per_anchor, seconds_per_repair)
    result['evaluations'] = ev.evaluations
    return result


def cap(ev, anchors, intervals, max_anchors, must):
    """Remove anchors (never the first, the last or a forced one) until at most max_anchors remain, each time the one
    whose two intervals merged leave the least area without a source."""
    anchors, dropped = list(anchors), []
    by_pair = {(r['a'], r['b']): r for r in intervals}
    while len(anchors) > max(max_anchors, 2):
        options = []
        for i in range(1, len(anchors) - 1):
            if anchors[i] in must:
                continue
            merged = ev.interval(anchors[i - 1], anchors[i + 1])
            before = by_pair[(anchors[i - 1], anchors[i])]['hole_area'] + by_pair[(anchors[i], anchors[i + 1])]['hole_area']
            options.append((merged['hole_area'] - before, i, merged))
        if not options:
            break
        extra, i, merged = min(options, key=lambda o: o[0])
        dropped.append({'frame': anchors[i], 'extra_hole_area': round(extra, 5)})
        by_pair[(anchors[i - 1], anchors[i + 1])] = merged
        del anchors[i]
    return anchors, [by_pair[(anchors[k], anchors[k + 1])] for k in range(len(anchors) - 1)], dropped


def cost(anchors, intervals, seconds_per_anchor=None, seconds_per_repair=None):
    repairs = sum(r['repair_frames'] for r in intervals)
    # frames_with_holes is an upper bound of the repair calls: the renderer repairs a region once and carries it on,
    # and fills slivers on the CPU
    out = {'anchor_calls': len(anchors), 'frames_with_holes': repairs, 'v100_calls_at_most': len(anchors) + repairs,
           'hole_area_frames': round(sum(r['hole_area'] for r in intervals), 4),
           'min_high': min((r['min_high'] for r in intervals if r['frames']), default=1.0),
           'max_hole': max((r['max_hole'] for r in intervals), default=0.0)}
    if seconds_per_anchor is not None and seconds_per_repair is not None:
        out['estimated_v100_seconds'] = round(len(anchors) * seconds_per_anchor + repairs * seconds_per_repair, 1)
    return out


def fixed(package, every, plan_scale=None, seconds_per_anchor=None, seconds_per_repair=None, unreliable=(), engine=None):
    """Anchors every `every` frames (and the last), evaluated the same way."""
    from .package import Package
    if engine is None:
        pkg = package if plan_scale is None else Package(package.root if hasattr(package, 'root') else package, scale=plan_scale)
        engine = Engine(pkg, unreliable=unreliable)
    pkg = engine.pkg
    anchors = list(range(pkg.frames[0], pkg.frames[-1] + 1, int(every)))
    if anchors[-1] != pkg.frames[-1]:
        anchors.append(pkg.frames[-1])
    ev = Evaluator(engine)
    intervals = [ev.interval(anchors[k], anchors[k + 1]) for k in range(len(anchors) - 1)]
    return {'schema': 'opencode.frame-plan/1', 'package': pkg.root, 'plan_size': [pkg.width, pkg.height], 'preset': f'fixed-{every}',
            'anchors': anchors, 'intervals': intervals, 'cost': cost(anchors, intervals, seconds_per_anchor, seconds_per_repair)}


def dumps(result):
    return json.dumps(result, ensure_ascii=False, indent=1)
