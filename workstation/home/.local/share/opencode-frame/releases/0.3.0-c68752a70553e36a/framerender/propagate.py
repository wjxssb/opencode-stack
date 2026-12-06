"""Bidirectional propagation over one interval between two anchors (2026-11-09, the user: "Anchor A → → → Middle,
Anchor B ← ← ← Middle … 不能简单按距离平均两张图片 … 每个关键帧区间应独立处理").

Interval(engine, a, b, A, B) carries anchor A forward and anchor B backward and walks the frames between them in order.
Each frame's candidate:
  1. both chains rendered from their anchors and fused (reproject.fuse): agreeing trusted pixels blended by trust and
     nearness, one trusted candidate taken alone, trusted but disagreeing ones marked for repair;
  2. where neither anchor reaches (no history: uncovered, come into view), the last repaired frame of this interval
     carried forward fills in, so a region repaired once stays the same in the frames after it instead of being
     repaired again, differently, in each;
  3. where no chain reaches but the surface was seen before the interval and hidden since (a back that turns into
     view again, a wall behind someone walking past), the appearance memory answers by the surface point itself
     (memory(m, want) = appearance.Memory.lookup): what was accepted is shown again, not invented again;
  4. what is left without a trusted source is the hole mask. `repair(m, candidate)` (a V100 inpaint, or the CPU fill)
     returns the repaired frame, which then becomes the source of the repair chain.

No frame outside [a, b] is read or written: an interval is recomputed alone when one of its anchors changes. With a
memory, its result also depends on what the memory holds (the renderer puts the memory's version in the step's key).

fill(image, valid, ids)  the CPU repair: holes filled from the pixels around them (push-pull), from the same object
                         where it has any. It invents nothing; it only lets the frame be looked at and encoded.
"""
import numpy as np

from .reproject import HIGH, MEDIUM, REPAIRED, fuse


def _pushpull(img, w):
    """img (H, W, C) with weights w (H, W) in [0, 1]: a value everywhere, the valid ones kept."""
    levels = []
    a, ww = img * w[:, :, None], w.astype('float64')
    while ww.shape[0] > 1 or ww.shape[1] > 1:
        levels.append((a, ww))
        H, W = ww.shape
        ph, pw = H % 2, W % 2
        a2 = np.pad(a, ((0, ph), (0, pw), (0, 0)))
        w2 = np.pad(ww, ((0, ph), (0, pw)))
        a = a2.reshape(a2.shape[0] // 2, 2, a2.shape[1] // 2, 2, -1).sum(axis=(1, 3))
        ww = w2.reshape(w2.shape[0] // 2, 2, w2.shape[1] // 2, 2).sum(axis=(1, 3))
        # normalise, so each level holds averages with a confidence of at most 1
        with np.errstate(invalid='ignore', divide='ignore'):
            mean = np.where(ww[:, :, None] > 0, a / ww[:, :, None], 0.0)
        ww = np.minimum(ww, 1.0)
        a = mean * ww[:, :, None]
    with np.errstate(invalid='ignore', divide='ignore'):
        up = np.where(ww[:, :, None] > 0, a / ww[:, :, None], 0.0)
    for a_l, w_l in reversed(levels):
        H, W = w_l.shape
        coarse = np.repeat(np.repeat(up, 2, axis=0), 2, axis=1)[:H, :W]
        with np.errstate(invalid='ignore', divide='ignore'):
            here = np.where(w_l[:, :, None] > 0, a_l / np.maximum(w_l, 1e-12)[:, :, None], 0.0)
        k = np.minimum(w_l, 1.0)[:, :, None]
        up = here * k + coarse * (1 - k)
    return up


def fill(image, valid, ids=None):
    """image with every pixel outside `valid` filled from around it: from the same object where it has valid pixels,
    else from anything."""
    img = np.nan_to_num(image.astype('float64'))
    valid = valid & np.all(np.isfinite(image), axis=2)
    out = img.copy()
    holes = ~valid
    if not holes.any():
        return image.astype('float32')
    if not valid.any():
        return np.full_like(image, 0.5, dtype='float32')
    todo = holes.copy()
    if ids is not None:
        for oid in np.unique(ids[holes]):
            mine = ids == oid
            have = valid & mine
            if have.sum() < 4:
                continue
            ys, xs = np.nonzero(mine)
            y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
            sub = _pushpull(img[y0:y1, x0:x1], have[y0:y1, x0:x1].astype('float64'))
            sel = holes[y0:y1, x0:x1] & mine[y0:y1, x0:x1]
            out[y0:y1, x0:x1][sel] = sub[sel]
            todo[y0:y1, x0:x1][sel] = False
    if todo.any():
        everything = _pushpull(img, valid.astype('float64'))
        out[todo] = everything[todo]
    return out.astype('float32')


class Interval:
    def __init__(self, engine, a, b, anchor_a, anchor_b, agree=0.08, memory=None, prefer_memory=False):
        if not a < b:
            raise ValueError(f'an interval needs a < b ({a}, {b})')
        self.engine, self.a, self.b = engine, a, b
        self.A, self.B = anchor_a, anchor_b
        self.agree = agree
        # memory(m, want) -> {'image', 'conf'}: the appearance memory's account of frame m's pixels (appearance.Memory.lookup).
        # It serves what no chain reaches: a surface seen before the interval and hidden since has no chain to either anchor.
        # prefer_memory: also where the chains are less than HIGH and the memory is more trusted than they are
        self.memory, self.prefer_memory = memory, prefer_memory
        self.fwd = engine.start(a, 0)
        self.bwd_states = {}
        state = engine.start(b, 1)
        for f in range(b - 1, a, -1):
            state = engine.step(state, f)
            self.bwd_states[f] = state
        self.repair = None          # (frame, picture, state carried from it)
        self.frames = {}

    def run(self, repair=None, min_area=0.002, on_frame=None):
        """Every frame strictly between the anchors, in order. repair(m, result) -> picture (or None to leave the holes)
        is called for a frame whose holes cover more than min_area of it. on_frame(m, result) sees each result."""
        for m in range(self.a + 1, self.b):
            r = self.frame(m)
            if repair is not None and r['stats']['hole_share'] > min_area:
                picture = repair(m, r)
                if picture is not None:
                    r = self.repaired(m, r, picture)
            if on_frame is not None:
                on_frame(m, r)
            self.frames[m] = {k: v for k, v in r.items() if k == 'stats'}
        return self.frames

    def frame(self, m):
        eng = self.engine
        self.fwd = eng.step(self.fwd, m)
        bwd = self.bwd_states.pop(m)
        fi = eng.render(self.fwd, {0: (self.a, self.A)})
        bi = eng.render(bwd, {1: (self.b, self.B)})
        img, conf, stats, disagree = fuse(fi, self.fwd, bi, bwd, m - self.a, self.b - m, agree=self.agree)
        source = np.where(conf <= 0, -1, np.where(self.fwd.conf >= bwd.conf, 0, 1)).astype('int8')
        from_repair = np.zeros(conf.shape, dtype=bool)
        if self.repair is not None:
            rf, picture, rstate = self.repair
            rstate = eng.step(rstate, m)
            self.repair = (rf, picture, rstate)
            ri = eng.render(rstate, {2: (rf, picture)})
            use = (conf < MEDIUM) & (rstate.conf >= MEDIUM) & np.isfinite(ri[:, :, 0])
            img = np.where(use[:, :, None], ri, img)
            conf = np.where(use, rstate.conf, conf).astype('float32')
            source = np.where(use, 2, source).astype('int8')
            from_repair = use
        from_memory = np.zeros(conf.shape, dtype=bool)
        if self.memory is not None:
            want = ~(conf >= MEDIUM) | ~np.isfinite(img[:, :, 0])
            if self.prefer_memory:
                want |= conf < HIGH
            if want.any():
                got = self.memory(m, want)
                from_memory = want & (got['conf'] >= MEDIUM) & (got['conf'] > conf) & np.isfinite(got['image'][:, :, 0])
                img = np.where(from_memory[:, :, None], got['image'], img)
                conf = np.where(from_memory, got['conf'], conf).astype('float32')
                source = np.where(from_memory, 3, source).astype('int8')
        hole = ~(conf >= MEDIUM) | ~np.isfinite(img[:, :, 0])
        medium = ~hole & (conf < HIGH)
        stats = {**stats, 'frame': m, 'hole_share': round(float(hole.mean()), 5), 'medium_share': round(float(medium.mean()), 5),
                 'high_share': round(float((~hole & ~medium).mean()), 5), 'from_repair_share': round(float(from_repair.mean()), 5),
                 'from_memory_share': round(float(from_memory.mean()), 5),
                 'disagree_share': round(float(disagree.mean()), 5)}
        return {'frame': m, 'image': img, 'conf': conf, 'hole': hole, 'medium': medium, 'disagree': disagree, 'source': source,
                'fwd_conf': self.fwd.conf, 'bwd_conf': bwd.conf, 'stats': stats}

    def repaired(self, m, r, picture):
        """Take the repaired frame m: it fills its own holes now, and is carried forward for the frames after it."""
        picture = picture.astype('float32')
        if picture.shape != r['image'].shape:
            raise ValueError(f'repaired frame {m} is {picture.shape}, the frame is {r["image"].shape}')
        state = self.engine.start(m, 2)
        # the repaired picture is trusted where it was trusted already and, where it was a hole, as far as a repair is
        # (MEDIUM): the verifier and later frames treat it as model output, not as carried history
        state.conf = np.where(r['hole'], MEDIUM, np.maximum(r['conf'], MEDIUM)).astype('float32')
        state.trust = state.conf.copy()
        state.reason = np.where(r['hole'], REPAIRED, state.reason).astype('uint8')
        self.repair = (m, picture, state)
        out = dict(r)
        out['image'] = picture
        out['repaired'] = r['hole'].copy()
        out['conf'] = state.conf
        out['stats'] = {**r['stats'], 'repaired_share': r['stats']['hole_share']}
        return out
