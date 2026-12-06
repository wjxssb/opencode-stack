"""3D appearance memory: what every surface looked like when a picture of it was accepted, kept on the surface itself
(2026-11-09, the user: "需要一个3D 外观记忆层 … 当前系统主要是在帧与帧之间传递像素，但人物转身、摄像机绕物体运动时，已经生成过的
衣服颜色、纹理和物体表面细节可能会丢失。多视角 Reference Bank … 角色身份一致性").

The reprojection engine carries pixels from frame to frame along the motion vectors: a surface that goes out of sight
(the character turns, an arm passes in front of the body, the camera goes round a pillar) has no chain back to the
picture that showed it, and the model paints it again, differently. The memory does not follow frames. Every pixel of
a Geometry Package has canonical coordinates (Package.canon: the surface point in its object's own coordinates before
deformation, the same in every frame and from every side), so "the same surface point" is an equality of two numbers,
however long it was hidden and whatever moved in between.

Memory        the views of one shot and what is built from them:
  views       every accepted picture (an anchor, a region the model repaired) with its frame's canonical coordinates.
              lookup(frame) finds, for each pixel of a frame, the same surface point in the views: a cell index gives a
              pixel near it, Gauss-Newton on the view's canonical map gives the place to a fraction of a pixel, and the
              match is kept only if the canonical coordinates there agree to within half a pixel's footprint and the
              surface is seen from the same side. A point the view does not show has no pixel with its coordinates:
              visibility needs no depth test. The colour is resampled once, from the view that shows the point with the
              most detail under the most similar light; the earliest view wins unless a later one is clearly better.
  atlas       per object, the colour of each surface cell when it was first seen (several cell sizes, first seen wins):
              what the shot's frames are measured against (identity, texture drift), which surface is still unseen, and
              what is handed to the next shot of the same asset.
  bank        the multi-view Reference Bank: per object, the best crop for each direction it has been seen from; the
              crops nearest a frame's view of the object go to the image model as references.

What is kept is what was observed, not a material (2026-11-09, the user: "由图像投影到三维表面的纹理，不等于天然正确的 PBR 材质 …
不能可靠分离时，保留原始观测图及其相机和置信度信息，不要强行生成错误材质"). Every picture taken in is an observation with its
record: which object (by uid, Package.uids: the scene's own id of the object, not its name), which surface cells, the
picture's file and hash, the frame's camera, how the surface faced the camera (incidence: the confidence of a cell),
which step made the picture, and the scene snapshot it was seen under. A cell says what one observation saw:
  stable        observations of the cell agree (within the baseline's surface threshold): the cell's colour
  view-dependent  a later observation from another direction (more than SAME_SIDE_DEG away) disagrees: its colours are
                kept beside the cell for that direction, never averaged into it
  lighting      cannot be told from the surface colour here: every observation says `lighting: baked, not separated`
  conflict      a later observation from the same direction disagrees: recorded, the cell keeps what was first accepted,
                and what that picture adds elsewhere on the object is flagged unconfirmed (recalled, counted as not
                seen, replaced by the next accepted picture that agrees)
  review        the object's material changed since (a scene diff): held, counted as not seen, replaced by the next
                accepted picture of it
  unknown       no observation: sample() gives NaN and level 0, coverage() counts it
There is no albedo, roughness or normal map here and nothing claims one.

The trust of a match is the detail the view can give (its footprint on the surface against the frame's) times how the
surface faced the light then and now (the picture's shading is baked in; a surface that has turned is still the right
colour, and is trusted less). The model never sees any of this as conditioning: it is used to take pixels, to choose
references and to check what the model made.
"""
import hashlib
import json
import math
import os
import zlib

import numpy as np

from .imageio import read, write
from .measures import dilate
from .reproject import CORNERS, HIGH, MEDIUM, bilinear

DETAIL = 0.9                    # as in reproject: a source pixel may spread over 1/0.9 pixels before detail is missing
CELLS = (2.0, 4.0, 8.0)         # index cell sizes, in footprints of the object in the view
BITS = 21
MATCH = 0.5                     # canonical coordinates must agree to this share of the larger pixel footprint
BETTER = 1.15                   # a later view replaces an earlier one only when this much more trusted
ATLAS = (512, 128, 32, 8)       # cells along an object's longest side, fine to coarse
PALETTE = 32                    # the atlas level identity is compared at
AZ, EL = 8, 3                   # the bank's view directions: azimuth x elevation bins in the object's own coordinates
MIN_PX = 150                    # an object smaller than this in a frame is not measured or banked
UNCONFIRMED, VIEW_DEPENDENT, REVIEW = 1, 2, 4      # what a cell's flag says of the observation it holds
PENDING = UNCONFIRMED | REVIEW                     # held, but not relied on: recalled, counted as not seen, written again by the next accepted picture
NO_OBSERVATION = int(np.iinfo('int32').min)        # a cell's view when the observation that wrote it has no record
LIGHTING = 'baked, not separated'
FIELDS = (('keys', 'int64', ()), ('rgb', 'float32', (3,)), ('view', 'int32', ()), ('conf', 'float32', ()), ('dir', 'int8', (3,)), ('flag', 'uint8', ()))


def pack(i):
    return i[:, 0] + (i[:, 1] << BITS) + (i[:, 2] << (2 * BITS))


class Geometry:
    """A frame's canonical map and what follows from it: its derivative along the image, each pixel's footprint on the
    surface (canonical units per pixel, the larger singular value) and the canonical normal towards the viewer."""

    def __init__(self, pkg, f):
        self.pkg, self.frame = pkg, f
        self.ids = pkg.ids(f)
        self.canon = pkg.canon(f)
        self.geo = np.isfinite(self.canon[:, :, 0])
        self.ju, self.jv = self._along(1), self._along(0)
        with np.errstate(invalid='ignore'):
            a, b, d = (self.ju * self.ju).sum(-1), (self.ju * self.jv).sum(-1), (self.jv * self.jv).sum(-1)
            self.foot = np.sqrt(0.5 * (a + d) + np.sqrt(0.25 * (a - d) ** 2 + b * b)).astype('float32')
            # u runs right and v down, so (dC/du) x (dC/dv) points into a surface seen from outside
            n = -np.cross(self.ju, self.jv)
            self.normal = (n / np.maximum(np.linalg.norm(n, axis=-1, keepdims=True), 1e-20)).astype('float32')
        self.world_normal = pkg.normal(f)
        self.usable = self.geo & np.isfinite(self.foot) & (self.foot > 0)

    def _along(self, axis):
        c, ids = self.canon, self.ids
        d = np.diff(c, axis=axis)
        same = (ids[:, 1:] == ids[:, :-1]) if axis == 1 else (ids[1:, :] == ids[:-1, :])
        d[~same] = np.nan
        fwd, bwd = np.full(c.shape, np.nan, dtype='float32'), np.full(c.shape, np.nan, dtype='float32')
        if axis == 1:
            fwd[:, :-1], bwd[:, 1:] = d, d
        else:
            fwd[:-1, :], bwd[1:, :] = d, d
        hf, hb = np.isfinite(fwd[:, :, 0]), np.isfinite(bwd[:, :, 0])
        return np.where((hf & hb)[:, :, None], 0.5 * (fwd + bwd), np.where(hf[:, :, None], fwd, bwd)).astype('float32')

    def observed(self, oid, pix):
        """How the pixels pix (flat indices) of object oid are seen: the unit direction from each surface point to the
        camera in the object's own coordinates (through the inverse of its world matrix; for a body that deforms this
        is the object's frame, not the rest pose of each point: the package has no rest-space ray), and the incidence
        (the cosine between the world normal and that direction: 1 seen head on, 0 at a grazing angle)."""
        W = self.ids.shape[1]
        K = self.pkg.K(self.frame)
        ray = np.stack([(pix % W - K[0, 2]) / K[0, 0], (pix // W - K[1, 2]) / K[1, 1], np.ones(len(pix))], axis=1)
        back = -(ray / np.linalg.norm(ray, axis=1, keepdims=True)) @ self.pkg.w2c(self.frame)[:3, :3]
        cos = np.clip((np.nan_to_num(self.world_normal.reshape(-1, 3)[pix]) * back).sum(axis=1), 0.0, 1.0)
        entry = self.pkg.animation[self.frame].get(self.pkg.names.get(int(oid)))
        if entry:
            back = back @ np.linalg.inv(np.array(entry['matrix_world'], dtype='float64')[:3, :3]).T
        return back / np.maximum(np.linalg.norm(back, axis=1, keepdims=True), 1e-12), cos.astype('float32')

    def facing(self, oid):
        """The direction object oid is seen from in this frame, in its own coordinates (unit), and its pixels."""
        sel = (self.ids == oid) & self.usable
        if sel.sum() < MIN_PX:
            return None, int(sel.sum())
        n = self.normal[sel].astype('float64').mean(axis=0)
        return (n / max(np.linalg.norm(n), 1e-12)), int(sel.sum())


class View:
    """An accepted picture of a frame. mask: the pixels that are new information (None: all of them)."""

    def __init__(self, geometry, picture, mask=None, source='anchor', key=None, path=None, index=True):
        g = self.g = geometry
        self.frame, self.source, self.key, self.path = g.frame, source, key, path
        self.picture = np.nan_to_num(picture).astype('float32')
        self.ok = g.usable if mask is None else g.usable & mask
        self.H, self.W = g.ids.shape
        self.index = {}
        if not index:
            return
        flat = np.flatnonzero(self.ok)
        ids = g.ids.reshape(-1)[flat]
        canon, foot = g.canon.reshape(-1, 3), g.foot.reshape(-1)
        for oid in np.unique(ids):
            pix = flat[ids == oid]
            if oid == 0 or pix.size < 4:
                continue
            pts = canon[pix].astype('float64')
            h0 = float(np.median(foot[pix]))
            origin = pts.min(axis=0) - 8 * h0
            levels = []
            for m in CELLS:
                k = pack(np.floor((pts - origin) / (m * h0)).astype('int64'))
                keys, first = np.unique(k, return_index=True)
                levels.append((m * h0, keys, pix[first]))
            self.index[int(oid)] = (origin, levels)

    def seeds(self, oid, c):
        """A pixel of this view near each canonical point c (N, 3) of object oid: its flat index, or -1."""
        origin, levels = self.index[oid]
        seed = np.full(len(c), -1, dtype='int64')
        for h, keys, pix in levels:
            todo = np.flatnonzero(seed < 0)
            if not todo.size:
                break
            i = np.floor((c[todo] - origin) / h)
            inside = np.all((i >= 0) & (i < (1 << BITS)), axis=1)
            k = np.where(inside, pack(np.where(inside[:, None], i, 0).astype('int64')), -1)
            pos = np.minimum(np.searchsorted(keys, k), len(keys) - 1)
            hit = keys[pos] == k
            seed[todo[hit]] = pix[pos[hit]]
        return seed

    def sample(self, x, y, oid, arrays):
        """arrays of this view at (x, y), bilinear over the neighbours that are object oid. Returns ([values], found)."""
        g = self.g
        x0, y0 = np.floor(x).astype('int64'), np.floor(y).astype('int64')
        acc = [np.zeros((len(x), a.shape[2]), dtype='float64') for a in arrays]
        total = np.zeros(len(x), dtype='float64')
        for (dx, dy), w in zip(CORNERS, bilinear(x - x0, y - y0)):
            xx, yy = x0 + dx, y0 + dy
            inside = (xx >= 0) & (xx < self.W) & (yy >= 0) & (yy < self.H)
            xx, yy = np.clip(xx, 0, self.W - 1), np.clip(yy, 0, self.H - 1)
            w = np.where(inside & (g.ids[yy, xx] == oid) & g.geo[yy, xx], w, 0.0)
            for a, out in zip(arrays, acc):
                out += w[:, None] * np.nan_to_num(a[yy, xx])
            total += w
        found = total > 1e-6
        return [a / np.maximum(total, 1e-6)[:, None] for a in acc], found

    def match(self, oid, c, foot, normal, world_normal):
        """Where the surface points c of object oid are in this view. Returns x, y (float), trust in 0-1 (0: not here)
        and the colour there."""
        g = self.g
        n = len(c)
        x, y, conf, rgb = np.zeros(n, dtype='float32'), np.zeros(n, dtype='float32'), np.zeros(n, dtype='float32'), np.zeros((n, 3), dtype='float32')
        seed = self.seeds(oid, c)
        at = np.flatnonzero(seed >= 0)
        if not at.size:
            return x, y, conf, rgb
        c, foot = c[at].astype('float64'), foot[at]
        px, py = (seed[at] % self.W).astype('float64'), (seed[at] // self.W).astype('float64')
        for _ in range(5):
            xi, yi = np.clip(np.rint(px), 0, self.W - 1).astype('int64'), np.clip(np.rint(py), 0, self.H - 1).astype('int64')
            (here,), found = self.sample(px, py, oid, [g.canon])
            r = np.where(found[:, None], c - here, 0.0)
            ju, jv = np.nan_to_num(g.ju[yi, xi]).astype('float64'), np.nan_to_num(g.jv[yi, xi]).astype('float64')
            a, b, d = (ju * ju).sum(1), (ju * jv).sum(1), (jv * jv).sum(1)
            gu, gv = (ju * r).sum(1), (jv * r).sum(1)
            det = a * d - b * b
            good = det > 1e-12 * np.maximum(a * d, 1e-30)
            dx = np.where(good, (d * gu - b * gv) / np.where(good, det, 1.0), 0.0)
            dy = np.where(good, (a * gv - b * gu) / np.where(good, det, 1.0), 0.0)
            px = np.clip(px + np.clip(dx, -4, 4), 0, self.W - 1)
            py = np.clip(py + np.clip(dy, -4, 4), 0, self.H - 1)
        xi, yi = np.clip(np.rint(px), 0, self.W - 1).astype('int64'), np.clip(np.rint(py), 0, self.H - 1).astype('int64')
        (here, colour), found = self.sample(px, py, oid, [g.canon, self.picture])
        res = np.linalg.norm(c - here, axis=1)
        vfoot = g.foot[yi, xi]
        with np.errstate(invalid='ignore', divide='ignore'):
            ok = found & self.ok[yi, xi] & (g.ids[yi, xi] == oid) & (res < MATCH * np.maximum(foot, vfoot))
            ok &= (g.normal[yi, xi] * normal[at]).sum(1) > 0.2                    # the same side of the surface
            detail = np.clip(foot / (DETAIL * vfoot), 0.0, 1.0)
            light = 0.5 + 0.5 * np.clip((g.world_normal[yi, xi] * world_normal[at]).sum(1), 0.0, 1.0)
        x[at], y[at], rgb[at] = px, py, colour
        conf[at] = np.where(ok, np.nan_to_num(detail * light), 0.0)
        return x, y, conf, rgb


class Atlas:
    """One object's surface by cell, at several cell sizes. A cell holds what one observation saw of it: the colour, the
    observation (`view`), its confidence (`conf`: the incidence the surface was seen at; NaN: kept before this was
    recorded), the direction it was seen from in the object's coordinates (`dir`, x127; 0,0,0: not recorded) and a flag.
    A cell keeps the colour it was first given; it is written again only while pending or by an explicit update.
    variants: per direction bin, the palette cells as an observation from that direction saw them when it disagreed
    with the cells (view-dependent appearance: kept beside the cell, not mixed into it)."""

    def __init__(self, lo, hi):
        lo, hi = np.asarray(lo, dtype='float64'), np.asarray(hi, dtype='float64')
        self.size = float(max((hi - lo).max(), 1e-9)) * 1.02
        self.lo = lo - 0.01 * self.size
        self.levels = {n: self._empty() for n in ATLAS}
        self.variants = {}
        self.last = {'new': {}, 'replaced': {}}       # cells per level the last absorb() wrote

    @staticmethod
    def _empty():
        return {k: np.zeros((0, *shape), dtype) for k, dtype, shape in FIELDS}

    def _keys(self, n, c):
        return pack(np.clip(np.floor((c - self.lo) / (self.size / n)), 0, n - 1).astype('int64'))

    def _find(self, n, c):
        L = self.levels[n]
        k = self._keys(n, c)
        if not L['keys'].size:
            return np.zeros(len(c), dtype='int64'), np.zeros(len(c), dtype=bool)
        pos = np.minimum(np.searchsorted(L['keys'], k), len(L['keys']) - 1)
        return pos, L['keys'][pos] == k

    @staticmethod
    def _cells(k, rgb, conf, direction):
        """Points grouped by cell key: the keys, and per cell the mean colour, mean confidence and mean direction."""
        keys, inverse = np.unique(k, return_inverse=True)
        count = np.bincount(inverse, minlength=len(keys)).astype('float64')
        mean = np.stack([np.bincount(inverse, weights=rgb[:, ch], minlength=len(keys)) / count for ch in range(3)], axis=1)
        cf = np.full(len(keys), np.nan) if conf is None else np.bincount(inverse, weights=conf, minlength=len(keys)) / count
        d = np.zeros((len(keys), 3), dtype='int8')
        if direction is not None:
            v = np.stack([np.bincount(inverse, weights=direction[:, ch], minlength=len(keys)) for ch in range(3)], axis=1)
            d = np.rint(127 * v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)).astype('int8')
        return keys, mean.astype('float32'), cf.astype('float32'), d

    def absorb(self, c, rgb, foot, view=0, conf=None, direction=None, flag=0, replace=None):
        """Surface points with their colours and footprints, into every level whose cells are no smaller than the
        point's footprint (so the cells of a level touch along the surface). conf, direction: per point, the incidence
        and the direction it is seen from. A cell the atlas holds is left as it is, unless it is pending (under review, or unconfirmed), or
        replace says so: 'lower' (the held observation has a lower confidence than this one) or 'all'. Returns how many
        points were new at their finest level (first seen); `last` has the cells written per level."""
        new = np.zeros(len(c), dtype=bool)
        done = np.zeros(len(c), dtype=bool)
        self.last = {'new': {}, 'replaced': {}}
        for n in ATLAS:
            use = (foot <= self.size / n) | (n == ATLAS[-1])
            if not use.any():
                continue
            L = self.levels[n]
            k = self._keys(n, c[use])
            _, have = self._find(n, c[use])
            first = use & ~done
            new[np.flatnonzero(use)[~have]] |= first[use][~have]
            done |= use
            cf, dr = (None if conf is None else conf[use]), (None if direction is None else direction[use])
            if have.any() and (replace or (L['flag'] & PENDING).any()):
                keys, mean, ccf, cdir = self._cells(k[have], rgb[use][have], None if cf is None else cf[have], None if dr is None else dr[have])
                at = np.searchsorted(L['keys'], keys)
                again = (L['flag'][at] & PENDING) > 0
                if replace == 'all':
                    again[:] = True
                elif replace == 'lower':
                    with np.errstate(invalid='ignore'):
                        again |= ccf > L['conf'][at]          # a confidence that was not recorded (NaN) is not known to be lower
                i = at[again]
                L['rgb'][i], L['view'][i], L['conf'][i], L['dir'][i], L['flag'][i] = mean[again], view, ccf[again], cdir[again], flag
                if again.any():
                    self.last['replaced'][n] = int(again.sum())
            if have.all():
                continue
            keys, mean, ccf, cdir = self._cells(k[~have], rgb[use][~have], None if cf is None else cf[~have], None if dr is None else dr[~have])
            fresh = {'keys': keys, 'rgb': mean, 'view': np.full(len(keys), view, dtype='int32'), 'conf': ccf, 'dir': cdir,
                     'flag': np.full(len(keys), flag, dtype='uint8')}
            order = np.argsort(np.concatenate([L['keys'], keys]), kind='stable')
            for name, _, _ in FIELDS:
                L[name] = np.concatenate([L[name], fresh[name]])[order]
            self.last['new'][n] = len(keys)
        return int(new.sum())

    def sample(self, c, foot, level=None, confirmed=False, normal=None):
        """The remembered colour of each surface point at the finest level that has it and whose cells are no smaller
        than the point's footprint (level given: that level only). confirmed: a pending cell counts as not held.
        normal: each point's outward normal in the object's coordinates; a cell then counts only for points that face
        the direction it was seen from (a cell is a box in space: at an edge it holds the face that was seen, and the
        face round the corner, which that view could not see, is not known by it). A cell whose direction was not
        recorded counts as before. Returns rgb (NaN where unseen) and the level used (0: unseen)."""
        rgb = np.full((len(c), 3), np.nan, dtype='float32')
        used = np.zeros(len(c), dtype='int32')
        for n in ((level,) if level else ATLAS):
            todo = np.flatnonzero((used == 0) & ((foot <= self.size / n) | (n == ATLAS[-1]) | bool(level)))
            if not todo.size:
                continue
            pos, have = self._find(n, c[todo])
            if confirmed and have.any():
                have &= (self.levels[n]['flag'][pos] & PENDING) == 0
            if normal is not None and have.any():
                d = self.levels[n]['dir'][pos].astype('float32')
                with np.errstate(invalid='ignore'):
                    have &= ~((d * normal[todo]).sum(axis=1) <= 0) | ~d.any(axis=1)
            rgb[todo[have]] = self.levels[n]['rgb'][pos[have]]
            used[todo[have]] = n
        return rgb, used

    def held(self, c, foot, field):
        """`field` (conf, dir, flag, view) of the cell each point's colour is recalled from (sample's choice); zeros
        where unseen."""
        out = np.zeros((len(c), *self.levels[ATLAS[0]][field].shape[1:]), dtype=self.levels[ATLAS[0]][field].dtype)
        used = np.zeros(len(c), dtype=bool)
        for n in ATLAS:
            todo = np.flatnonzero(~used & ((foot <= self.size / n) | (n == ATLAS[-1])))
            if not todo.size:
                continue
            pos, have = self._find(n, c[todo])
            out[todo[have]] = self.levels[n][field][pos[have]]
            used[todo[have]] = True
        return out

    def seen(self, c, foot, normal=None):
        """Whether each point's surface was seen with about the detail it is seen with now: the atlas has it at the
        finest level its footprint fits, or at the level above that one. Pending surface (under review, unconfirmed)
        is not seen: it is to be observed again. normal: as in sample (the side a cell was seen from)."""
        want = np.full(len(c), ATLAS[-1], dtype='int32')
        for n in ATLAS[::-1]:
            want[foot <= self.size / n] = n
        _, used = self.sample(c, foot, confirmed=True, normal=normal)
        return (used > 0) & (used * 4 >= want)

    def keep_variant(self, b, c, rgb, direction, view):
        """What an observation from direction bin b saw of surface the atlas holds otherwise: its palette cells, kept
        for that direction (the first such observation of a direction stays) and the cells marked view-dependent."""
        keys, mean, _, _ = self._cells(self._keys(PALETTE, c), rgb, None, None)
        L = self.levels[PALETTE]
        pos = np.minimum(np.searchsorted(L['keys'], keys), max(len(L['keys']) - 1, 0))
        hit = (L['keys'][pos] == keys) if L['keys'].size else np.zeros(len(keys), dtype=bool)
        L['flag'][pos[hit]] |= VIEW_DEPENDENT
        if b in self.variants:
            return False
        self.variants[b] = {'keys': keys, 'rgb': mean, 'dir': [round(float(v), 4) for v in direction], 'view': int(view)}
        return True

    def review(self):
        """Everything held is put under review (the object's material changed since it was observed)."""
        for L in self.levels.values():
            L['flag'] |= REVIEW

    def state(self):
        return {str(n): {k: v for k, v in L.items()} for n, L in self.levels.items()}

    def cells(self, n=PALETTE):
        return int(self.levels[n]['keys'].size)

    def count(self, n=PALETTE):
        """The cells of level n by what is known of the observation each holds."""
        L = self.levels[n]
        with np.errstate(invalid='ignore'):
            plain = (L['flag'] & (UNCONFIRMED | REVIEW)) == 0
            out = {'high': int((plain & (L['conf'] >= HIGH)).sum()), 'medium': int((plain & (L['conf'] >= MEDIUM) & (L['conf'] < HIGH)).sum()),
                   'low': int((plain & (L['conf'] < MEDIUM)).sum()), 'not_recorded': int((plain & np.isnan(L['conf'])).sum())}
        out.update(unconfirmed=int(((L['flag'] & UNCONFIRMED) > 0).sum()), review=int(((L['flag'] & REVIEW) > 0).sum()),
                   view_dependent=int(((L['flag'] & VIEW_DEPENDENT) > 0).sum()))
        return out

    def content(self):
        """What the atlas says of the surface, as a hash: the cells and their colours (as before the other fields
        existed, so a memory kept then has the hash it had)."""
        h = hashlib.sha256()
        for n in ATLAS:
            for k in ('keys', 'rgb'):
                h.update(np.ascontiguousarray(self.levels[n][k]).tobytes())
        return h.hexdigest()[:16]

    # ---- as bytes -----------------------------------------------------------------------------------------------------
    def dump(self, views=None):
        """The atlas as bytes that depend only on what it holds (no date, no file name): a JSON header, a newline, the
        arrays, deflated. views: a function over a `view` array (the store numbers observations across shots)."""
        arrays, head = [], {'schema': 'opencode.frame-atlas/2', 'lo': [float(v) for v in self.lo], 'size': float(self.size), 'levels': {}, 'variants': []}
        for n in ATLAS:
            L = self.levels[n]
            head['levels'][str(n)] = int(L['keys'].size)
            arrays += [np.ascontiguousarray(views(L[k]) if views and k == 'view' else L[k], dtype=dtype) for k, dtype, _ in FIELDS]
        for b in sorted(self.variants):
            v = self.variants[b]
            view = int(views(np.array([v['view']], dtype='int32'))[0]) if views else int(v['view'])
            head['variants'].append({'bin': b, 'cells': int(v['keys'].size), 'dir': v['dir'], 'view': view})
            arrays += [np.ascontiguousarray(v['keys'], dtype='int64'), np.ascontiguousarray(v['rgb'], dtype='float32')]
        return zlib.compress(json.dumps(head, sort_keys=True).encode() + b'\n' + b''.join(a.tobytes() for a in arrays), 6)

    @classmethod
    def load(cls, data):
        raw = zlib.decompress(data)
        cut = raw.index(b'\n')
        head = json.loads(raw[:cut])
        if head.get('schema') != 'opencode.frame-atlas/2':
            raise ValueError(f"not an atlas: {head.get('schema')}")
        atlas, at = cls([0, 0, 0], [1, 1, 1]), cut + 1
        atlas.lo, atlas.size = np.array(head['lo'], dtype='float64'), float(head['size'])

        def take(count, dtype, shape):
            nonlocal at
            size = count * int(np.prod(shape, dtype='int64')) * np.dtype(dtype).itemsize
            a = np.frombuffer(raw, dtype=dtype, count=size // np.dtype(dtype).itemsize, offset=at).reshape((count, *shape)).copy()
            at += size
            return a
        for n in ATLAS:
            atlas.levels[n] = {k: take(head['levels'][str(n)], dtype, shape) for k, dtype, shape in FIELDS}
        for v in head['variants']:
            atlas.variants[v['bin']] = {'keys': take(v['cells'], 'int64', ()), 'rgb': take(v['cells'], 'float32', (3,)), 'dir': v['dir'], 'view': v['view']}
        if at != len(raw):
            raise ValueError('the atlas does not end where its header says')
        return atlas

    @classmethod
    def legacy(cls, data):
        """An atlas kept as atlas.npz (before cells had records): the cells and colours; nothing is known of the
        observations behind them."""
        atlas = cls([0, 0, 0], [1, 1, 1])
        atlas.lo, atlas.size = np.array(data['lo'], dtype='float64'), float(data['size'])
        for n in ATLAS:
            L = atlas._empty()
            count = len(data[f'{n}_keys'])
            L.update(keys=np.array(data[f'{n}_keys'], dtype='int64'), rgb=np.array(data[f'{n}_rgb'], dtype='float32'),
                     view=np.full(count, NO_OBSERVATION, dtype='int32'),
                     conf=np.array(data[f'{n}_conf'], dtype='float32') if f'{n}_conf' in data else np.full(count, np.nan, dtype='float32'),
                     dir=np.array(data[f'{n}_dir'], dtype='int8') if f'{n}_dir' in data else np.zeros((count, 3), dtype='int8'),
                     flag=np.array(data[f'{n}_flag'], dtype='uint8') if f'{n}_flag' in data else np.zeros(count, dtype='uint8'))
            atlas.levels[n] = L
        return atlas


SAME_SIDE_DEG = 30.0        # a crop this near the direction a character is seen from shows the same side of it


def direction_bin(n):
    """The bank's slot for a viewing direction: azimuth and elevation bins; within 15 degrees of a pole the azimuth
    means nothing (a floor seen from above) and is 0."""
    el = min(EL - 1, int((math.asin(float(np.clip(n[2], -1, 1))) + math.pi / 2) / math.pi * EL))
    if abs(float(n[2])) > 0.966:
        return 0, el
    return int((math.atan2(n[1], n[0]) + math.pi) / (2 * math.pi) * AZ) % AZ, el


def asset_key(entry):
    """An object as an asset other shots can recognise: its name and the size and density of its mesh."""
    box = np.round(np.array(entry.get('bound_box_local') or [[0, 0, 0]], dtype='float64'), 4).tolist()
    body = json.dumps([entry['name'], box, entry.get('vertices'), entry.get('polygons')])
    return f"{entry['name']}-{hashlib.sha256(body.encode()).hexdigest()[:10]}"


def mesh_key(entry):
    """The size and density of an object's mesh without its name: what a memory kept without a scene snapshot is held
    against once the object may have been renamed."""
    box = np.round(np.array(entry.get('bound_box_local') or [[0, 0, 0]], dtype='float64'), 4).tolist()
    return hashlib.sha256(json.dumps([box, entry.get('vertices'), entry.get('polygons')]).encode()).hexdigest()[:16]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def band(incidence):
    """The confidence of an observation from how the surface faced the camera (the reprojection engine's bands)."""
    return 'high' if incidence >= HIGH else 'medium' if incidence >= MEDIUM else 'low'


class Memory:
    """thresholds: the verifier's ({}: none; None: framerender/baseline.json); its surface_chroma is what an observation
    of surface the memory holds may differ by before it is a disagreement. detect=False: observations are taken in
    without being held against the memory (a sequence measured against itself)."""

    def __init__(self, pkg, root=None, log=None, thresholds=None, detect=True):
        self.pkg = pkg
        self.root = os.path.abspath(root) if root else None
        self.views, self.records = {}, []          # views: record index -> View (the ones lookup searches)
        self.atlases, self.bank, self.primed = {}, {}, {}
        self._geometry = {}
        self.log = log or (lambda *a, **k: None)
        self.active = sorted(pkg.canon_objects)
        self.inactive = sorted(set(pkg.names) - pkg.canon_objects - {0})      # deforming objects of a package without the rest channel
        self.thresholds, self.detect = thresholds, detect
        self.conflicts = []                        # observations that disagreed with what was held, from the same side
        self.states = {}                           # name -> what the store said of the object when this shot took it (prime)
        self.origin = None                         # the store version this memory started from, and what of it was not used
        self.kept = None                           # what the store answered when this memory was committed

    # ---- geometry ---------------------------------------------------------------------------------------------------------
    def geometry(self, f):
        g = self._geometry.get(f)
        if g is None:
            g = self._geometry[f] = Geometry(self.pkg, f)
            kept = {v.frame for v in self.views.values()}
            for old in [k for k in list(self._geometry)[:-8] if k not in kept]:
                del self._geometry[old]
        return g

    def side(self, g, oid, pix):
        """The outward normals of pixels pix of object oid in its own coordinates, for telling which side of it a cell
        holds; None for a body that deforms (the direction its cells were seen from is in the object's frame, not in
        the rest pose its normals are in: the two cannot be compared, so its cells count for every side, as before)."""
        return None if oid in self.pkg.deforming else g.normal.reshape(-1, 3)[pix]

    def atlas(self, oid):
        a = self.atlases.get(oid)
        if a is None:
            box = np.array(self.pkg.objects[self.pkg.names[oid]].get('bound_box_local') or [[-1, -1, -1], [1, 1, 1]], dtype='float64')
            a = self.atlases[oid] = Atlas(box.min(axis=0), box.max(axis=0))
        return a

    def chroma_limit(self):
        """What two observations of one surface may differ by (chroma over the palette's cells, per object): the
        measured baseline's surface threshold. None: there is no baseline, and nothing is called a disagreement."""
        if self.thresholds is None:
            from .verify import load_thresholds
            self.thresholds = load_thresholds() or {}
        return self.thresholds.get('surface_chroma')

    # ---- taking a picture in -------------------------------------------------------------------------------------------
    def add(self, frame, picture, mask=None, source='anchor', key=None, path=None, sha256=None, bank=True, keep=True, provenance=None, replace=None):
        """An accepted picture of a frame: an observation. mask: the part of it that is new information (None: all of
        it; the rest is not taken in, e.g. what was carried from a view the memory has already). bank: the picture as a
        whole may serve as a reference crop. keep=False takes it into the atlas only. provenance: what made the picture
        (the ledger row, the step, the worker's receipt). replace: see update(). Returns its record: the picture's file
        and hash, the camera, the scene snapshot, and per object the cells written, how the surface faced the camera
        and how the picture agreed with what was held."""
        g = self.geometry(frame)
        view = View(g, picture, mask, source, key, path, index=keep)
        index = len(self.records)
        against = self._against(g, view, index, replace)
        full = sha256 if sha256 and len(sha256) == 64 else sha256_file(path) if path and os.path.isfile(path) else None
        camera = self.pkg.cameras.get(frame) or {}
        record = {'view': index, 'frame': frame, 'source': source, 'key': key, 'path': path,
                  'sha256': (sha256 or hashlib.sha256(np.ascontiguousarray(view.picture).tobytes()).hexdigest())[:16],
                  'mask': None if mask is None else hashlib.sha256(np.packbits(mask).tobytes()).hexdigest()[:16],
                  'px': int(view.ok.sum()), 'picture': {'path': path, 'sha256': full},
                  'camera': {k: camera.get(k) for k in ('fx', 'fy', 'cx', 'cy', 'world_to_camera_opencv')},
                  'snapshot': self.pkg.snapshot_sha256 or 'absent', 'lighting': LIGHTING, 'provenance': provenance, 'objects': {}}
        if replace:
            record['replace'] = replace
        if keep and view.index:
            self.views[index] = view
        flat = np.flatnonzero(view.ok)
        ids = g.ids.reshape(-1)[flat]
        for oid in np.unique(ids):
            if oid == 0:
                continue
            pix = flat[ids == oid]
            name = self.pkg.names[int(oid)]
            seen, cos = g.observed(int(oid), pix)
            verdict = against.get(name, {}).get('verdict')
            flag = UNCONFIRMED if verdict == 'conflict' and not replace else 0
            atlas = self.atlas(int(oid))
            new = atlas.absorb(g.canon.reshape(-1, 3)[pix].astype('float64'), view.picture.reshape(-1, 3)[pix], g.foot.reshape(-1)[pix], index,
                               conf=cos, direction=seen, flag=flag, replace=replace)
            towards = seen.mean(axis=0)
            entry = {'px': int(pix.size), 'first_seen_px': new, 'uid': self.pkg.uids.get(name), 'cells': {str(n): v for n, v in atlas.last['new'].items()},
                     'incidence': round(float(cos.mean()), 4), 'confidence': 'unconfirmed' if flag else band(float(cos.mean())),
                     'seen_from': [round(float(v), 4) for v in towards / max(np.linalg.norm(towards), 1e-12)]}
            if atlas.last['replaced']:
                entry['replaced'] = {str(n): v for n, v in atlas.last['replaced'].items()}
            record['objects'][name] = entry
        for name, row in against.items():
            record['objects'].setdefault(name, {'px': 0, 'first_seen_px': 0, 'uid': self.pkg.uids.get(name)})['against_memory'] = row
        if bank:
            for oid in np.unique(g.ids[g.usable]):
                facing, px = g.facing(int(oid))
                if oid and facing is not None:
                    name = self.pkg.names[int(oid)]
                    entry = record['objects'].setdefault(name, {'px': 0, 'first_seen_px': 0, 'uid': self.pkg.uids.get(name)})
                    entry['facing'], entry['bin'] = [round(float(v), 4) for v in facing], list(direction_bin(facing))
                    self._bank(int(oid), name, g, view.picture, record, facing, px, again=bool(replace))
        self.records.append(record)
        return record

    def update(self, frame, picture, replace='lower', **kw):
        """A new accepted keyframe over what is held: where it shows surface the memory has, the cell takes the new
        observation if the held one has a lower confidence (replace='lower') or whatever it has ('all'), and the
        bank's crop of that side is the new picture's. The memory before it is the store's version before this one
        (Store.commit keeps it; Store.rollback goes back to it)."""
        if replace not in ('lower', 'all'):
            raise ValueError(f'replace: lower or all, not {replace!r}')
        return self.add(frame, picture, source=kw.pop('source', 'update'), replace=replace, **kw)

    def _against(self, g, view, index, replace=None):
        """The picture against what the memory holds of the surfaces it shows, object by object, before any of it is
        taken in (the whole picture: what it adds is only as good as what it shows of the known). Within the baseline's
        threshold it agrees. Beyond it, seen from another direction than the cells were (more than SAME_SIDE_DEG): the
        appearance depends on the view, or the picture is inconsistent, and the two cannot be told apart here; the
        cells stay, what this direction saw is kept beside them. From the same direction, or when the direction the
        cells were seen from was not recorded: a conflict; unless the picture is an explicit update (replace): then it
        is the new look, said so, and the version before keeps the old."""
        limit = self.chroma_limit() if self.detect and self.atlases else None
        if limit is None:
            return {}
        out = {}
        for name, row in self.compare(g.frame, view.picture).items():
            if 'chroma' not in row:
                continue
            oid = self.pkg.objects[name]['id']
            verdict = {'chroma': row['chroma'], 'threshold': limit, 'level': row['level'], 'cells': row['cells'], 'verdict': 'agrees'}
            if row['chroma'] > limit:
                atlas = self.atlases[oid]
                pix = np.flatnonzero((g.ids == oid) & g.usable)
                c, foot = g.canon.reshape(-1, 3)[pix].astype('float64'), g.foot.reshape(-1)[pix]
                held = atlas.held(c, foot, 'dir').astype('float64')
                known = np.abs(held).sum(axis=1) > 0
                seen, _ = g.observed(oid, pix)
                angle = None
                if known.sum() >= MIN_PX:
                    a, b = held[known].mean(axis=0), seen[known].mean(axis=0)
                    angle = math.degrees(math.acos(float(np.clip(np.dot(a, b) / max(np.linalg.norm(a) * np.linalg.norm(b), 1e-12), -1, 1))))
                verdict['angle_deg'] = None if angle is None else round(angle, 1)
                if angle is not None and angle > SAME_SIDE_DEG:
                    towards = seen[known].mean(axis=0)
                    towards = towards / max(np.linalg.norm(towards), 1e-12)
                    b = '%d-%d' % direction_bin(towards)
                    kept = atlas.keep_variant(b, c[known], view.picture.reshape(-1, 3)[pix][known], towards, index)
                    verdict.update(verdict='view_dependent', direction=b, kept=kept,
                                   note='differs from another direction: view-dependent appearance or an inconsistent picture, not told apart here')
                elif replace:
                    verdict.update(verdict='updated', note=f'differs from what was held; an explicit update ({replace}): the cells take this picture, '
                                                           'the version before keeps what was held')
                else:
                    verdict.update(verdict='conflict', held_direction='recorded' if angle is not None else 'not recorded')
                    self.conflicts.append({'view': index, 'frame': g.frame, 'object': name, 'uid': self.pkg.uids.get(name), 'key': view.key, 'path': view.path,
                                           'chroma': row['chroma'], 'threshold': limit, 'threshold_from': self.thresholds.get('source'),
                                           'level': row['level'], 'cells': row['cells'], 'angle_deg': verdict['angle_deg'],
                                           'kept': 'the cells keep what was first accepted; what this picture adds to the object is unconfirmed'})
                    self.log(f"appearance memory: frame {g.frame} disagrees with what is held of {name} (chroma {row['chroma']} over {limit}): conflict")
            out[name] = verdict
        return out

    def _bank(self, oid, name, g, picture, record, facing, px, again=False):
        """The Reference Bank keeps, per object and direction, the view that shows the object largest; of a character,
        the first accepted one (a later picture of a character was itself made from the earlier crop: taking it instead
        is a copy of a copy, and the look drifts: the walk, frame 6 on). A crop under review, or again=True (an
        update), gives way to this picture's. A crop file is never written over: its name has the picture's hash."""
        slot = self.bank.setdefault(name, {})
        b = '%d-%d' % direction_bin(facing)
        character = oid in self.pkg.deforming
        if b in slot and not again and not slot[b].get('review') and (character or slot[b]['px'] >= px):
            return
        ys, xs = np.nonzero(g.ids == oid)
        H, W = g.ids.shape
        pad = max(8, int(0.12 * max(np.ptp(xs), np.ptp(ys))))
        x0, y0, x1, y1 = max(xs.min() - pad, 0), max(ys.min() - pad, 0), min(xs.max() + pad + 1, W), min(ys.max() + pad + 1, H)
        slot[b] = {'object': name, 'uid': self.pkg.uids.get(name), 'bin': b, 'frame': g.frame, 'view': record['view'], 'px': px,
                   'facing': [round(float(v), 4) for v in facing], 'box': [int(x0), int(y0), int(x1), int(y1)], 'path': None, 'original': record['picture']}
        if self.root:
            # cut out on grey: given the picture's whole rectangle, the model took the crop's pose and size with its
            # look (the legs stopped following the stride, the man grew: the walk, frames 2 to 7, silhouette 0.59
            # where the cut-out gives 0.8). A character is cut a little outside the mannequin: the person is wider
            # than it (a coat, hair)
            on = g.ids == oid
            if character:
                on = dilate(on, max(3, pad // 3))
            crop = np.where(on[y0:y1, x0:x1, None], picture[y0:y1, x0:x1], 0.5).astype('float32')
            p = os.path.join(self.root, 'references', f"{name}-{b}-f{g.frame}-{record['sha256'][:10]}.png")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if not os.path.exists(p):               # the same picture of the same frame: the same crop (a resumed run)
                write(p, crop)
            slot[b]['path'] = p

    def version(self):
        """What the memory holds, as a hash: a step that reads the memory has it in its key."""
        body = [(r['frame'], r['sha256'], r['mask'], r['source']) for r in self.records] + sorted(self.primed.items())
        return hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]

    # ---- reading it ------------------------------------------------------------------------------------------------------
    def lookup(self, frame, want=None, views=None):
        """The frame's pixels (those of `want`) from the views that show their surface. Returns image (NaN where no view
        does), conf, view (index, -1), x and y in that view."""
        g = self.geometry(frame)
        H, W = g.ids.shape
        want = g.usable if want is None else g.usable & want
        image = np.full((H * W, 3), np.nan, dtype='float32')
        conf, which = np.zeros(H * W, dtype='float32'), np.full(H * W, -1, dtype='int16')
        sx, sy = np.zeros(H * W, dtype='float32'), np.zeros(H * W, dtype='float32')
        flat = np.flatnonzero(want)
        ids = g.ids.reshape(-1)[flat]
        canon, foot, normal, wn = g.canon.reshape(-1, 3), g.foot.reshape(-1), g.normal.reshape(-1, 3), g.world_normal.reshape(-1, 3)
        for oid in np.unique(ids):
            pix = flat[ids == oid]
            c, f, n, w = canon[pix], foot[pix], normal[pix], wn[pix]
            for vi, view in self.views.items():
                if int(oid) not in view.index or (views is not None and vi not in views):
                    continue
                x, y, cf, rgb = view.match(int(oid), c, f, n, w)
                take = (cf > 0) & (cf > conf[pix] * np.where(which[pix] >= 0, BETTER, 0.0))
                at = pix[take]
                image[at], conf[at], which[at], sx[at], sy[at] = rgb[take], cf[take], vi, x[take], y[take]
        return {'image': image.reshape(H, W, 3), 'conf': conf.reshape(H, W), 'view': which.reshape(H, W), 'x': sx.reshape(H, W), 'y': sy.reshape(H, W)}

    def recall(self, frame, level=None):
        """The frame as the atlas remembers it: each pixel the colour of its surface cell when first seen (as coarse as
        the cells; NaN where unseen), with the level used. This is what crosses to another shot of the same assets.
        Pending surface is recalled too (it is the best there is until it is seen again); coverage() and compare()
        do not count it."""
        g = self.geometry(frame)
        H, W = g.ids.shape
        image, used = np.full((H * W, 3), np.nan, dtype='float32'), np.zeros(H * W, dtype='int32')
        flat = np.flatnonzero(g.usable)
        ids = g.ids.reshape(-1)[flat]
        for oid in np.unique(ids):
            if int(oid) not in self.atlases:
                continue
            pix = flat[ids == oid]
            image[pix], used[pix] = self.atlases[int(oid)].sample(g.canon.reshape(-1, 3)[pix].astype('float64'), g.foot.reshape(-1)[pix], level)
        return image.reshape(H, W, 3), used.reshape(H, W)

    def coverage(self, frame):
        """Per object in the frame: its pixels, and the share whose surface the memory has seen with enough detail
        (the rest is unknown: never observed, or pending)."""
        g = self.geometry(frame)
        out, seen_map = {}, np.zeros(g.ids.shape, dtype=bool)
        flat = np.flatnonzero(g.usable)
        ids = g.ids.reshape(-1)[flat]
        for oid in np.unique(ids):
            pix = flat[ids == oid]
            if int(oid) in self.atlases:
                seen = self.atlases[int(oid)].seen(g.canon.reshape(-1, 3)[pix].astype('float64'), g.foot.reshape(-1)[pix], self.side(g, int(oid), pix))
            else:
                seen = np.zeros(pix.size, dtype=bool)
            seen_map.reshape(-1)[pix] = seen
            if pix.size >= MIN_PX:
                out[self.pkg.names[int(oid)]] = {'px': int(pix.size), 'seen': round(float(seen.mean()), 4)}
        return out, seen_map

    def compare(self, frame, picture):
        """A picture of a frame against the memory, per object: the colour error at the memory's resolution (`error`:
        texture, colour and shading together), the same without what a whole palette cell changed by (`texture`), and
        over the palette's cells (`palette`: the object's colours whatever the texture does; `chroma`: the same with the
        brightness divided out; `level`: the cells used, coarser for an object small in the frame). No face model: a
        character's identity here is the colour of its surface, point by point. Pending surface is not compared against
        (under review: its material changed; unconfirmed: the picture it came from disagreed with the memory)."""
        g = self.geometry(frame)
        img = np.nan_to_num(picture).reshape(-1, 3)
        flat = np.flatnonzero(g.usable)
        ids = g.ids.reshape(-1)[flat]
        out = {}
        for oid in np.unique(ids):
            pix = flat[ids == oid]
            atlas = self.atlases.get(int(oid))
            if pix.size < MIN_PX or atlas is None:
                continue
            c, foot = g.canon.reshape(-1, 3)[pix].astype('float64'), g.foot.reshape(-1)[pix]
            rgb, used = atlas.sample(c, foot, confirmed=True, normal=self.side(g, int(oid), pix))
            # at the memory's resolution: the picture averaged over the cell each pixel's colour is recalled from, where
            # the pixels now cover at least half of that cell (a cell holds the mean of what was first seen in it)
            now, fine = np.zeros((len(pix), 3)), np.zeros(len(pix), dtype=bool)
            for n in np.unique(used[used > 0]):
                sel = np.flatnonzero(used == n)
                _, inverse, count = np.unique(atlas._keys(int(n), c[sel]), return_inverse=True, return_counts=True)
                now[sel] = np.stack([np.bincount(inverse, weights=img[pix][sel][:, ch]) / count for ch in range(3)], axis=1)[inverse]
                fine[sel] = (np.bincount(inverse, weights=foot[sel] ** 2) >= 0.5 * (atlas.size / n) ** 2)[inverse]
            row = {'px': int(pix.size), 'known': round(float((used > 0).mean()), 4), 'fine': round(float(fine.mean()), 4)}
            if fine.sum() >= MIN_PX:
                row['error'] = round(float(np.abs(now[fine] - rgb[fine]).mean()), 5)
            detail = fine & (used > PALETTE)
            if detail.sum() >= MIN_PX:
                # the texture alone: both sides less their own mean over the palette cell, so a surface that only got
                # lighter or darker (it turned to the light) does not count
                _, inverse, count = np.unique(atlas._keys(PALETTE, c[detail]), return_inverse=True, return_counts=True)
                diff = now[detail] - rgb[detail]
                mean = np.stack([np.bincount(inverse, weights=diff[:, ch]) / count for ch in range(3)], axis=1)
                row['texture'] = round(float(np.abs(diff - mean[inverse]).mean()), 5)
            for level in (PALETTE, ATLAS[-1]):      # the palette's cells, or coarser ones when the object is small in the frame
                # both sides over the same pixels: the picture now and what the memory recalls for each of them, where
                # the memory is at least as fine as these cells
                known = fine & (used >= level)
                if known.sum() < MIN_PX:
                    continue
                _, inverse = np.unique(atlas._keys(level, c[known]), return_inverse=True)
                count = np.bincount(inverse)
                big = count >= 12
                if count[big].sum() < 0.5 * (used > 0).sum():
                    continue
                now = np.stack([np.bincount(inverse, weights=img[pix][known][:, ch]) / count for ch in range(3)], axis=1)
                then = np.stack([np.bincount(inverse, weights=rgb[known][:, ch]) / count for ch in range(3)], axis=1)
                chroma = np.abs(now[big] / np.maximum(now[big].sum(1, keepdims=True), 1e-6) - then[big] / np.maximum(then[big].sum(1, keepdims=True), 1e-6)).sum(1)
                row.update(palette=round(float(np.average(np.abs(now[big] - then[big]).mean(1), weights=count[big])), 5),
                           chroma=round(float(np.average(chroma, weights=count[big])), 5), cells=int(big.sum()), level=level)
                break
            out[self.pkg.names[int(oid)]] = row
        return out

    def references(self, frame, limit=3, least=0.01):
        """Reference crops for generating frame: for the objects it shows (largest first), the banked view nearest the
        direction the object is seen from now. A crop under review is not handed out (a reference is an instruction
        to the model, and the object's material is no longer the one in it). Returns [{'object', 'path', 'frame',
        'angle_deg', ...}]."""
        g = self.geometry(frame)
        rows = []
        for name, slot in self.bank.items():
            oid = self.pkg.objects.get(name, {}).get('id')
            if not oid:
                continue
            facing, px = g.facing(oid)
            if facing is None or px < least * g.ids.size:
                continue
            def angle(e):
                return math.degrees(math.acos(float(np.clip(np.dot(e['facing'], facing), -1, 1))))
            have = [e for e in slot.values() if e.get('path') and not e.get('review') and not (e['frame'] == frame and e.get('shot') is None)]
            character = oid in self.pkg.deforming
            near = [e for e in have if angle(e) <= SAME_SIDE_DEG] if character else []
            # a character: the earliest accepted crop that shows this side (an earlier shot's first), so every frame is
            # made from the picture that set the look; else the crop nearest in direction
            best = min(near, key=lambda e: (e.get('shot') is None, -1 if e.get('view') is None else e['view'])) if near else min(have, key=angle, default=None)
            if best:
                rows.append({**best, 'angle_deg': round(angle(best), 1), 'px_now': px, 'character': character})
        rows.sort(key=lambda r: (not r['character'], -r['px_now']))
        return rows[:limit]

    def observations(self, name):
        """This shot's observations of an object, as the store keeps them: (record index, row) for every picture that
        showed it (the store keeps the ones a cell, a reference crop or a conflict refers to)."""
        rows = []
        for r in self.records:
            o = r['objects'].get(name)
            if o is not None:
                rows.append((r['view'], {'frame': r['frame'], 'source': r['source'], 'key': r['key'], 'picture': r['picture'], 'pixels_sha256': r['sha256'],
                                         'mask': r['mask'], 'camera': r['camera'], 'snapshot': r['snapshot'], 'lighting': r['lighting'],
                                         'provenance': r['provenance'], 'package': self.pkg.root, **{k: v for k, v in o.items() if k != 'uid'}}))
        return rows

    # ---- keeping it ------------------------------------------------------------------------------------------------------
    def summary(self):
        objects = {}
        for oid, atlas in self.atlases.items():
            name = self.pkg.names[oid]
            state = self.states.get(name) or {}
            objects[name] = {'asset': asset_key(self.pkg.objects[name]), 'cells': {str(n): int(L['keys'].size) for n, L in atlas.levels.items()},
                             'directions': sorted(self.bank.get(name, {})), 'character': oid in self.pkg.deforming, 'primed': name in self.primed,
                             'uid': self.pkg.uids.get(name), 'uid_source': self.pkg.uid_source.get(name),
                             'identity': state.get('identity') or ('uid' if self.pkg.uid_source.get(name) == 'property' else 'name'),
                             'state': state.get('state') or 'active', 'surface': atlas.count(), 'view_dependent_directions': sorted(atlas.variants)}
        return {'schema': 'opencode.frame-appearance/1', 'package': self.pkg.root, 'views': self.records, 'version': self.version(), 'objects': objects,
                'references': [e for slot in self.bank.values() for e in slot.values()],
                'without_memory': [self.pkg.names[i] for i in self.inactive],
                'note': None if not self.inactive else 'these objects deform and the package has no rest channel (geopack-1.1.0): their surface cannot be '
                                                       'followed, so they have no appearance memory',
                'snapshot': self.pkg.snapshot_sha256 or 'absent', 'lighting': LIGHTING, 'conflicts': self.conflicts,
                'conflict_threshold': {'surface_chroma': self.chroma_limit(), 'from': (self.thresholds or {}).get('source')} if self.detect else None,
                'store': self.origin, 'kept': self.kept}

    def save(self):
        """appearance.json (the views, the bank, what is covered) under root; the pictures stay where they are."""
        if not self.root:
            return None
        os.makedirs(self.root, exist_ok=True)
        p = os.path.join(self.root, 'appearance.json')
        json.dump(self.summary(), open(p + '.tmp', 'w'), indent=1, ensure_ascii=False)
        os.replace(p + '.tmp', p)
        return p

    def export_assets(self, assets):
        """Each object's atlas and reference crops into assets/<asset key>/: the form shots kept them in before the
        store (store.Store: versions, identity, a journal). Still read by prime() and imported by the store; the
        renderer keeps a shot with Store.commit."""
        out = []
        for oid, atlas in self.atlases.items():
            name = self.pkg.names[oid]
            if name in self.primed and not any(name in r['objects'] for r in self.records):
                continue
            root = os.path.join(assets, asset_key(self.pkg.objects[name]))
            os.makedirs(root, exist_ok=True)
            arrays = {f'{n}_{k}': v for n, L in atlas.levels.items() for k, v in L.items()}
            np.savez_compressed(os.path.join(root, 'atlas.tmp.npz'), lo=atlas.lo, size=atlas.size, **arrays)
            os.replace(os.path.join(root, 'atlas.tmp.npz'), os.path.join(root, 'atlas.npz'))
            refs = []
            for b, e in self.bank.get(name, {}).items():
                if e.get('path') and os.path.exists(e['path']):
                    dst = os.path.join(root, f'reference-{b}.png')
                    if os.path.abspath(e['path']) != dst:
                        write(dst, read(e['path'], 3))
                    refs.append({**e, 'path': dst, 'shot': e.get('shot') or self.pkg.root})
            body = {'schema': 'opencode.frame-asset/1', 'asset': os.path.basename(root), 'object': name, 'from_package': self.pkg.root,
                    'cells': {str(n): int(L['keys'].size) for n, L in atlas.levels.items()}, 'references': refs}
            json.dump(body, open(os.path.join(root, 'asset.json'), 'w'), indent=1, ensure_ascii=False)
            out.append(body)
        return out

    def prime(self, assets):
        """Take what earlier shots kept of this package's objects: their atlases (identity, coverage, recall) and their
        reference crops. assets: a checkout of the store (Store.checkout: found by uid, held against the scene
        snapshot), or a folder of asset directories as kept before the store (found by name and mesh). Returns the
        names primed."""
        if os.path.exists(os.path.join(assets, 'checkout.json')):
            return self._prime_checkout(assets)
        for name, entry in self.pkg.objects.items():
            oid = entry.get('id')
            root = os.path.join(assets, asset_key(entry)) if oid else None
            if not root or not os.path.exists(os.path.join(root, 'asset.json')) or oid not in self.pkg.canon_objects:
                continue
            atlas = self.atlases[oid] = Atlas.legacy(np.load(os.path.join(root, 'atlas.npz')))
            body = json.load(open(os.path.join(root, 'asset.json')))
            slot = self.bank.setdefault(name, {})
            for e in body['references']:
                crop = os.path.join(root, os.path.basename(e['path']))      # beside asset.json, wherever the assets were copied to
                if os.path.exists(crop):
                    slot[e['bin']] = {**e, 'path': crop}
            self.primed[name] = atlas.content()     # what the atlas holds, not the file's bytes (an archive carries its date)
            self.states[name] = {'uid': self.pkg.uids.get(name), 'identity': 'name', 'state': 'active', 'binding': 'name and mesh (kept before the store)'}
        return sorted(self.primed)

    def _prime_checkout(self, root):
        body = json.load(open(os.path.join(root, 'checkout.json')))
        self.origin = {k: body.get(k) for k in ('store', 'version', 'snapshot', 'unused')}
        for name, o in body['objects'].items():
            oid = self.pkg.objects.get(name, {}).get('id')
            if not o.get('use') or not oid or oid not in self.pkg.canon_objects:
                continue
            with open(os.path.join(root, o['atlas']), 'rb') as f:
                atlas = self.atlases[oid] = Atlas.load(f.read())
            # the store numbers an object's observations across shots; here they are below zero, this shot's from zero
            for held in [L['view'] for L in atlas.levels.values()]:
                held[held >= 0] = -(held[held >= 0] + 1)
            for v in atlas.variants.values():
                v['view'] = -(v['view'] + 1) if v['view'] >= 0 else v['view']
            slot = self.bank.setdefault(name, {})
            for e in o.get('references') or []:
                crop = os.path.join(root, e['path'])
                if os.path.exists(crop):
                    slot[e['bin']] = {**e, 'object': name, 'path': crop}
            review = sum(atlas.count(n)['review'] for n in ATLAS)      # cells whose material changed since (a scene diff): the store flagged them
            self.primed[name] = atlas.content() + (f':review{review}' if review else '')
            self.states[name] = o
        return sorted(self.primed)


def surface_consistency(pkg, pictures, log=None):
    """A sequence against itself on the surface: every frame compared with what its surfaces looked like when the
    sequence first showed them, then taken in (first seen wins). Unlike a comparison with the frame before, this sees
    a surface that comes back after being hidden. Returns {frame: {object: row}} (Memory.compare's rows) and the memory
    (its atlas: every surface cell as the sequence first showed it)."""
    memory = Memory(pkg, detect=False)
    rows = {}
    for i, f in enumerate(sorted(pictures)):
        rows[f] = memory.compare(f, pictures[f]) if i else {}
        memory.add(f, pictures[f], source='sequence', bank=False, keep=False)      # only the atlas is used here
        if log and i % 12 == 0:
            log(f'surface: frame {f}')
    return rows, memory
