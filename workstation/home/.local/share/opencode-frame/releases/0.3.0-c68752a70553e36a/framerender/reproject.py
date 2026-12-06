"""TemporalReprojectionEngine: what frame t can take from frame s of the same shot, from the scene's own geometry, so the
image model does not have to re-guess every frame (2026-11-09, the user: "利用 Blender 已知的三维数据，将上一帧的视觉信息
映射到下一帧").

link(t, s)   for each pixel of frame t (s = t-1 or t+1): where its surface is in frame s (the decoded motion vectors), and
             how far to trust that, from evidence only:
               - the flow back from s lands on the pixel again (forward-backward check: occlusion, disocclusion)
               - the vectors agree with the objects' own world matrices, unless the object deforms
               - the surface there is the same object (object ids) and the same face (normals within 30 degrees, after
                 turning them as the object turned)
               - its depth is what it should be: the surface's plane, moved as its object moved, cut by the neighbour's
                 ray (1 % where the matrices explain the motion, 6 % for deforming objects)
               - it is inside frame s
               - the object is not one whose look depends on the view (glass, mirrors, hair: `unreliable`)
             The confidence is the product of those terms; the reason code names the term that failed.
State        a coordinate map carried along a chain of links: for every pixel, which source picture (an anchor, or a
             frame whose holes were repaired) it comes from, where in it, the map's derivative there, and how much trust
             is left. Pictures are resampled once, from their source, at the end: carrying colours from frame to frame
             would blur them a little more at every step. Where the map magnifies (a face turning towards the camera, a
             dolly in) the source holds less detail than the frame needs: `conf` is the trust times the share of the
             frame's detail the source can give (reason `stretched` when that is what is missing).
predict      where every surface pixel would be in frame s if each object moved only as its world matrix did: the
             independent account the vectors are checked against (and, with objects=False, camera_flow: the motion of
             a world standing still, which proves the vectors' decoding and direction in motion_check).

Background pixels (no surface, infinite depth) are static at infinity: they take the motion vectors' value (zero for a
camera that only moves) and must stay background.
"""
import numpy as np

HIGH, MEDIUM = 0.8, 0.4
CREASE = np.cos(np.radians(30))     # neighbours facing more than 30 degrees apart are different faces: never blended
DETAIL = 0.9                        # a source pixel may spread over 1/0.9 pixels of the frame before detail is missing
OK, OUT_OF_FRAME, DISOCCLUDED, DEPTH_CONFLICT, FLOW_INCONSISTENT, UNRELIABLE, REPAIRED, NO_SOURCE, STRETCHED = range(9)
REASONS = ['ok', 'out_of_frame', 'disoccluded', 'depth_conflict', 'flow_inconsistent', 'unreliable_material', 'repaired',
           'no_source', 'stretched']
UNRELIABLE_WORDS = ('glass', 'mirror', 'window', 'water', 'hair', 'fur', 'chrome', 'transparent')
CORNERS = ((0, 0), (1, 0), (0, 1), (1, 1))
IDENTITY = (1.0, 0.0, 0.0, 1.0)     # d(x, y)/d(column, row) of a map that is its own frame: dx/dc, dx/dr, dy/dc, dy/dr


def bilinear(fx, fy):
    return ((1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy)


class Link:
    """How frame t's pixels come from frame s: the four neighbours around each source point, their weights once the
    invalid ones are dropped, the confidence of the link and the reason it is low."""

    def __init__(self, t, s, qx, qy, nx, ny, weights, conf, reason):
        self.t, self.s, self.qx, self.qy, self.nx, self.ny, self.w, self.conf, self.reason = t, s, qx, qy, nx, ny, weights, conf, reason

    def gather(self, arr):
        """arr of frame s sampled at the source points with the valid neighbours' weights (NaN where there are none)."""
        a = arr if arr.ndim == 3 else arr[:, :, None]
        total = self.w.sum(axis=0)
        acc = np.zeros(self.w.shape[1:] + (a.shape[2],), dtype='float64')
        for k in range(4):
            acc += np.where(self.w[k][:, :, None] > 0, self.w[k][:, :, None] * a[self.ny[k], self.nx[k]], 0.0)
        with np.errstate(invalid='ignore', divide='ignore'):
            out = (acc / total[:, :, None]).astype('float32')
        out[total <= 0] = np.nan
        return out if arr.ndim == 3 else out[:, :, 0]


class Engine:
    def __init__(self, package, unreliable=()):
        self.pkg = package
        self.H, self.W = package.height, package.width
        self.gx, self.gy = np.meshgrid(np.arange(self.W, dtype='float32'), np.arange(self.H, dtype='float32'))
        names = {n.lower(): i for i, n in package.names.items()}
        marked = {package.objects[n]['id'] for n in unreliable if n in package.objects}
        for name, oid in names.items():
            mats = ' '.join(m or '' for m in package.objects[package.names[oid]].get('materials') or []).lower()
            if any(w in name or w in mats for w in UNRELIABLE_WORDS):
                marked.add(oid)
        self.unreliable = marked
        self.reliability = np.ones(max(package.names, default=0) + 2, dtype='float32')
        for oid in marked:
            self.reliability[oid] = 0.3

    # ---- the geometry's own account -------------------------------------------------------------------------------------
    def _matrix(self, f, oid):
        name = self.pkg.names.get(int(oid))
        a = self.pkg.animation.get(f, {}).get(name) if name else None
        return np.array(a['matrix_world'], dtype='float64') if a else None

    def predict(self, t, s, objects=True):
        """Every surface pixel of frame t carried to frame s by the cameras and (objects=True) each object's world matrix:
        displacement, depth there, and the point and its unit normal in camera s's coordinates."""
        pkg = self.pkg
        K_t, K_s = pkg.K(t), pkg.K(s)
        z = pkg.depth(t).astype('float64')
        fin = np.isfinite(z)
        rays = np.stack([(self.gx - K_t[0, 2]) / K_t[0, 0], (self.gy - K_t[1, 2]) / K_t[1, 1], np.ones_like(self.gx)], axis=-1)
        c2w = np.linalg.inv(pkg.w2c(t))
        world = (rays * np.where(fin, z, 0)[:, :, None]) @ c2w[:3, :3].T + c2w[:3, 3]
        normal = pkg.normal(t).astype('float64')
        if objects:
            ids = pkg.ids(t)
            for oid in np.unique(ids[fin]):
                Mt, Ms = self._matrix(t, oid), self._matrix(s, oid)
                if Mt is None or Ms is None or np.allclose(Mt, Ms, atol=1e-9):
                    continue
                sel = (ids == oid) & fin
                A = Ms @ np.linalg.inv(Mt)
                world[sel] = world[sel] @ A[:3, :3].T + A[:3, 3]
                # normals turn with the inverse transpose (the object may be scaled)
                normal[sel] = normal[sel] @ (np.linalg.inv(Ms[:3, :3]).T @ Mt[:3, :3].T).T
        w2c = pkg.w2c(s)
        cam = world @ w2c[:3, :3].T + w2c[:3, 3]
        n_cam = normal @ w2c[:3, :3].T
        n_cam /= np.maximum(np.linalg.norm(n_cam, axis=-1, keepdims=True), 1e-12)
        zs = cam[:, :, 2]
        ahead = fin & (zs > 1e-6)
        with np.errstate(invalid='ignore', divide='ignore'):
            u = K_s[0, 0] * cam[:, :, 0] / zs + K_s[0, 2]
            v = K_s[1, 1] * cam[:, :, 1] / zs + K_s[1, 2]
        flow = np.stack([u - self.gx, v - self.gy], axis=-1).astype('float32')
        flow[~ahead] = np.nan
        depth = np.where(fin, np.where(ahead, zs, np.nan), np.inf).astype('float32')
        return {'flow': flow, 'z': depth, 'point': cam, 'normal': n_cam}

    def camera_flow(self, t, s):
        """Displacement to frame s and depth there of every surface pixel of frame t, as if the world stood still."""
        p = self.predict(t, s, objects=False)
        return p['flow'], p['z']

    def motion_check(self, t, s):
        """The decoded motion vectors against the cameras, on surfaces that stood still between t and s: if the
        convention (pair, direction, signs) were wrong, they would disagree by the size of the motion."""
        static = np.isin(self.pkg.ids(t), sorted(self.pkg.object_static(t, s))) & np.isfinite(self.pkg.depth(t))
        cam, _ = self.camera_flow(t, s)
        mv = self.pkg.flow(t, 'prev' if s == t - 1 else 'next')
        err = np.linalg.norm(cam - mv, axis=-1)[static]
        mag = np.linalg.norm(cam, axis=-1)[static]
        return {'t': t, 's': s, 'static_pixels': int(static.sum()), 'median_error_px': float(np.median(err)) if err.size else None,
                'p95_error_px': float(np.percentile(err, 95)) if err.size else None,
                'median_motion_px': float(np.median(mag)) if mag.size else None}

    # ---- one link ------------------------------------------------------------------------------------------------------
    def link(self, t, s):
        pkg = self.pkg
        H, W = self.H, self.W
        F = pkg.flow(t, 'prev' if s == t - 1 else 'next')
        qx, qy = self.gx + F[:, :, 0], self.gy + F[:, :, 1]
        ids_t, ids_s = pkg.ids(t), pkg.ids(s)
        z_t, z_s = pkg.depth(t), pkg.depth(s)
        surface = np.isfinite(z_t)
        inside = (qx >= -0.5) & (qx <= W - 0.5) & (qy >= -0.5) & (qy <= H - 0.5)
        x0f, y0f = np.floor(np.nan_to_num(qx, nan=-9.0)), np.floor(np.nan_to_num(qy, nan=-9.0))
        fx, fy = qx - x0f, qy - y0f
        x0, y0 = x0f.astype('int64'), y0f.astype('int64')
        # the objects' own account of the motion: where it explains the vectors the depth there is known to 1 %; where
        # it does not, the object deforms (declared by its modifiers, or not: then the vectors are doubted too)
        P = self.predict(t, s)
        speed = np.hypot(F[:, :, 0], F[:, :, 1])
        gap = np.nan_to_num(np.linalg.norm(F - P['flow'], axis=-1), nan=1e6)
        explained = surface & (gap <= 0.5 + 0.02 * speed)
        declared = np.isin(ids_t, sorted(pkg.deforming)) if pkg.deforming else np.zeros_like(surface)
        sigma = 0.75 + 0.05 * speed
        c_geo = np.where(surface & ~explained & ~declared, np.exp(-np.minimum(gap / sigma, 30.0) ** 2), 1.0)
        tol = np.where(explained, 0.01, 0.06)
        K_s = pkg.K(s)
        plane = (P['normal'] * P['point']).sum(axis=-1)
        n_s = pkg.normal(s).astype('float64') @ pkg.w2c(s)[:3, :3].T
        nx, ny, w = [], [], []
        for (dx, dy), wt in zip(CORNERS, bilinear(fx, fy)):
            xi, yi = np.clip(x0 + dx, 0, W - 1), np.clip(y0 + dy, 0, H - 1)
            within = (x0 + dx >= 0) & (x0 + dx < W) & (y0 + dy >= 0) & (y0 + dy < H)
            same = ids_s[yi, xi] == ids_t
            zs = z_s[yi, xi]
            ray = np.stack([(xi - K_s[0, 2]) / K_s[0, 0], (yi - K_s[1, 2]) / K_s[1, 1], np.ones(xi.shape)], axis=-1)
            along = (P['normal'] * ray).sum(axis=-1)
            with np.errstate(invalid='ignore', divide='ignore'):
                # the depth the surface has on this neighbour's ray: its plane there; a ray grazing the plane says
                # little, so there the point's own depth
                z_plane = plane / along
                grazing = (np.abs(along) < 0.1 * np.linalg.norm(ray, axis=-1)) | ~(z_plane > 0)
                z_want = np.where(grazing, P['z'], z_plane)
                deep = np.abs(zs - z_want) <= tol * z_want + 1e-6
                # a deforming surface is only roughly where its object's matrix puts it: its own depth counts as well
                deep |= ~explained & (np.abs(zs - z_t) <= tol * z_t + 1e-6)
                deep = np.where(surface, deep, ~np.isfinite(zs))
            facing = ~surface | ((n_s[yi, xi] * P['normal']).sum(axis=-1) >= CREASE)
            nx.append(xi)
            ny.append(yi)
            w.append(np.where(within & same & deep & facing & inside, wt, 0.0).astype('float32'))
        w = np.stack(w)
        nx, ny = np.stack(nx), np.stack(ny)
        cover = w.sum(axis=0)
        link = Link(t, s, qx, qy, nx, ny, w, None, None)
        # the flow from s back to t, at the source point, must land on this pixel again
        back = link.gather(pkg.flow(s, 'next' if s == t - 1 else 'prev'))
        fb = np.hypot(qx + back[:, :, 0] - self.gx, qy + back[:, :, 1] - self.gy)
        c_fb = np.where(np.isfinite(fb), np.exp(-(np.nan_to_num(fb) / sigma) ** 2), 0.0)
        # a source point near an edge (of the object, of a face, of the frame) loses the neighbours beyond it, and with
        # them weight: cover says so
        rel = self.reliability[np.clip(ids_t, 0, len(self.reliability) - 1)]
        conf = (np.clip(cover, 0, 1) * c_fb * c_geo * rel).astype('float32')
        reason = np.full((H, W), OK, dtype='uint8')
        same_any = np.zeros((H, W), dtype=bool)
        for k in range(4):
            same_any |= ids_s[ny[k], nx[k]] == ids_t
        reason[(conf < HIGH) & (rel < 1)] = UNRELIABLE
        reason[(conf < HIGH) & ((c_fb < 0.5) | (c_geo < 0.5))] = FLOW_INCONSISTENT
        reason[(cover <= 0) & same_any] = DEPTH_CONFLICT
        reason[(cover <= 0) & ~same_any] = DISOCCLUDED
        reason[~inside] = OUT_OF_FRAME
        link.conf, link.reason = conf, reason
        return link

    # ---- chains --------------------------------------------------------------------------------------------------------
    def start(self, frame, source):
        """A state at a source picture's own frame: every pixel from itself, trusted as far as its object allows."""
        rel = self.reliability[np.clip(self.pkg.ids(frame), 0, len(self.reliability) - 1)]
        jac = np.stack([np.full((self.H, self.W), v, dtype='float32') for v in IDENTITY])
        return State(frame, np.full((self.H, self.W), source, dtype='int16'), self.gx.copy(), self.gy.copy(), rel.copy(),
                     np.full((self.H, self.W), OK, dtype='uint8'), np.zeros((self.H, self.W), dtype='int16'), rel.copy(), jac)

    def step(self, state, t):
        """The state carried from its frame to the adjacent frame t."""
        link = self.link(t, state.frame)
        src_n = np.stack([state.src[link.ny[k], link.nx[k]] for k in range(4)])
        # the source picture of each pixel: the one of its strongest valid neighbour that has one; then only neighbours
        # from that picture count
        best = np.argmax(link.w * (src_n >= 0), axis=0)
        chosen = np.take_along_axis(src_n, best[None], axis=0)[0]
        w = link.w * (src_n == chosen[None]) * (chosen >= 0)[None]
        total = w.sum(axis=0)
        ok = total > 0
        # each neighbour's source point, moved to the link's point along the map's derivative there: exact for a map that
        # is locally affine however many of the neighbours are valid (no snapping towards the valid ones)
        ax, ay, ac = (np.zeros((self.H, self.W)) for _ in range(3))
        for k in range(4):
            j, i = link.ny[k], link.nx[k]
            ox, oy = link.qx - i, link.qy - j
            J = state.jac[:, j, i]
            use = w[k] > 0
            ax += np.where(use, w[k] * (state.x[j, i] + J[0] * ox + J[1] * oy), 0.0)
            ay += np.where(use, w[k] * (state.y[j, i] + J[2] * ox + J[3] * oy), 0.0)
            ac += np.where(use, w[k] * state.trust[j, i], 0.0)
        with np.errstate(invalid='ignore', divide='ignore'):
            x, y, c = ax / total, ay / total, ac / total
        ok &= np.isfinite(x) & np.isfinite(y)
        x = np.where(ok, x, np.nan).astype('float32')
        y = np.where(ok, y, np.nan).astype('float32')
        src = np.where(ok, chosen, -1).astype('int16')
        trust = np.where(ok, link.conf * np.nan_to_num(c), 0.0).astype('float32')
        carried = np.stack([np.take_along_axis(np.stack([state.jac[d][link.ny[k], link.nx[k]] for k in range(4)]), best[None], axis=0)[0]
                            for d in range(4)])
        jac = self.derivative(x, y, src, t, carried)
        detail = detail_kept(jac)
        conf = np.where(ok, trust * detail, 0.0).astype('float32')
        inherited = state_reason(state, link, best)
        own = np.where(link.reason == OK, inherited, link.reason)
        reason = np.where(ok, np.where(conf < HIGH, np.where((trust >= HIGH) | ((own == OK) & (detail < 1)), STRETCHED, own), OK),
                          np.where(link.reason == OK, NO_SOURCE, link.reason)).astype('uint8')
        age = np.where(ok, np.take_along_axis(np.stack([state.age[link.ny[k], link.nx[k]] for k in range(4)]), best[None], axis=0)[0] + 1, 0).astype('int16')
        return State(t, src, x, y, conf, reason, age, trust, jac)

    def chain(self, anchor_frame, source, frames):
        """States for the given frames, in order, carried from the anchor one frame at a time."""
        state = self.start(anchor_frame, source)
        out = {anchor_frame: state}
        for f in frames:
            state = self.step(state, f)
            out[f] = state
        return out

    def derivative(self, x, y, src, f, fallback):
        """d(source x, y)/d(column, row) of a coordinate map in frame f, from neighbours on the same face with the same
        source (central where both sides are, one-sided where one is); `fallback` where there is none."""
        ids = self.pkg.ids(f)
        n = self.pkg.normal(f)
        bg = ~np.isfinite(self.pkg.depth(f))
        ok = src >= 0
        out = fallback.astype('float32').copy()
        for axis, (ix, iy) in ((1, (0, 2)), (0, (1, 3))):
            a = [slice(None), slice(None)]
            b = [slice(None), slice(None)]
            a[axis], b[axis] = slice(1, None), slice(None, -1)
            a, b = tuple(a), tuple(b)
            pair = ok[a] & ok[b] & (src[a] == src[b]) & (ids[a] == ids[b]) & \
                ((bg[a] & bg[b]) | ((n[a] * n[b]).sum(axis=-1) >= CREASE))
            for comp, arr in ((ix, x), (iy, y)):
                d = np.where(pair, arr[a] - arr[b], 0.0)
                acc = np.zeros(ok.shape)
                cnt = np.zeros(ok.shape)
                acc[b] += d          # forward difference, at the first pixel of each pair
                cnt[b] += pair
                acc[a] += d          # backward difference, at the second
                cnt[a] += pair
                with np.errstate(invalid='ignore', divide='ignore'):
                    out[comp] = np.where(cnt > 0, acc / np.maximum(cnt, 1), out[comp])
        return out

    # ---- pictures ------------------------------------------------------------------------------------------------------
    def render(self, state, sources):
        """The picture a state describes: each pixel sampled once from its source picture, only from neighbours on the
        same object and face there (no blending across an edge). sources: {index: (frame, image H x W x C)}. Holes are
        NaN."""
        channels = next(iter(sources.values()))[1].shape[2] if sources else 3
        out = np.full((self.H, self.W, channels), np.nan, dtype='float32')
        want = self.pkg.ids(state.frame)
        for index, (frame, image) in sources.items():
            sel = (state.src == index) & np.isfinite(state.x) & np.isfinite(state.y)
            if not sel.any():
                continue
            ids_src = self.pkg.ids(frame)
            n_src = self.pkg.normal(frame)
            bg_src = ~np.isfinite(self.pkg.depth(frame))
            x, y = state.x[sel], state.y[sel]
            x0, y0 = np.floor(x).astype('int64'), np.floor(y).astype('int64')
            fx, fy = x - x0, y - y0
            xn, yn = np.clip(np.rint(x).astype('int64'), 0, self.W - 1), np.clip(np.rint(y).astype('int64'), 0, self.H - 1)
            n_near = n_src[yn, xn]
            surface = ~bg_src[yn, xn]
            acc = np.zeros((x.size, channels), dtype='float64')
            tot = np.zeros(x.size, dtype='float64')
            for (dx, dy), wt in zip(CORNERS, bilinear(fx, fy)):
                xi, yi = np.clip(x0 + dx, 0, self.W - 1), np.clip(y0 + dy, 0, self.H - 1)
                valid = (ids_src[yi, xi] == want[sel]) & (x0 + dx >= 0) & (x0 + dx < self.W) & (y0 + dy >= 0) & (y0 + dy < self.H) & \
                    (~surface | ((n_src[yi, xi] * n_near).sum(axis=-1) >= CREASE))
                acc += (wt * valid)[:, None] * image[yi, xi]
                tot += wt * valid
            near = image[yn, xn]
            with np.errstate(invalid='ignore', divide='ignore'):
                vals = np.where((tot > 1e-6)[:, None], acc / tot[:, None], near)
            out[sel] = vals.astype('float32')
        return out


class State:
    """conf = trust (the links' confidences multiplied along the chain) x the share of detail the source can give."""

    def __init__(self, frame, src, x, y, conf, reason, age, trust, jac):
        self.frame, self.src, self.x, self.y, self.conf, self.reason, self.age = frame, src, x, y, conf, reason, age
        self.trust, self.jac = trust, jac

    def holes(self, low=MEDIUM):
        return (self.src < 0) | (self.conf < low)

    def stretch(self):
        """The smaller singular value of the map's derivative: source pixels per pixel of this frame, along the
        direction that has the fewest (below 1: magnified)."""
        return singular_values(self.jac)[1]


def singular_values(jac):
    a, b, c, d = (j.astype('float64') for j in jac)
    s = a * a + b * b + c * c + d * d
    det = a * d - b * c
    root = np.sqrt(np.maximum(s * s - 4 * det * det, 0))
    return np.sqrt((s + root) / 2), np.sqrt(np.maximum(s - root, 0) / 2)


def detail_kept(jac):
    """The share of the frame's detail its source can give: in each direction, the source pixels per frame pixel up to
    DETAIL (a band-limited picture magnified by m keeps 1/m of its band in that direction)."""
    s1, s2 = singular_values(jac)
    kept = np.minimum(1.0, s1 / DETAIL) * np.minimum(1.0, s2 / DETAIL)
    return np.where(np.isfinite(kept), kept, 1.0).astype('float32')


def state_reason(state, link, best):
    """A pixel trusted less than HIGH whose own link is fine inherited its doubt: keep the reason it had."""
    return np.take_along_axis(np.stack([state.reason[link.ny[k], link.nx[k]] for k in range(4)]), best[None], axis=0)[0]


def fuse(fwd_img, fwd_state, bwd_img, bwd_state, distance_fwd, distance_bwd, agree=0.08):
    """One frame from the chain coming forward from the earlier anchor and the one coming back from the later one.
    Per pixel: the trusted candidate when only one is; where both are and they agree, both, weighted by trust and by
    nearness to their anchor; where both are trusted but disagree, the more trusted one, and the pixel is marked for
    repair (a disagreement is a defect of one of them, not something to average away)."""
    cf = np.where(np.isfinite(fwd_img[:, :, 0]), fwd_state.conf, 0.0)
    cb = np.where(np.isfinite(bwd_img[:, :, 0]), bwd_state.conf, 0.0)
    f_ok, b_ok = cf >= MEDIUM, cb >= MEDIUM
    a = np.nan_to_num(fwd_img)
    b = np.nan_to_num(bwd_img)
    diff = np.abs(a - b).mean(axis=2)
    near_f = 1.0 / max(distance_fwd, 1)
    near_b = 1.0 / max(distance_bwd, 1)
    wf, wb = cf * near_f, cb * near_b
    with np.errstate(invalid='ignore', divide='ignore'):
        blend = (a * wf[:, :, None] + b * wb[:, :, None]) / (wf + wb)[:, :, None]
    both = f_ok & b_ok
    agreeing = both & (diff <= agree)
    out = np.where(agreeing[:, :, None], blend, np.where((cf >= cb)[:, :, None], a, b))
    out = np.where((f_ok | b_ok)[:, :, None], out, np.nan)
    conf = np.where(agreeing, np.maximum(cf, cb), np.where(f_ok | b_ok, np.maximum(cf, cb) * np.where(both, 0.5, 1.0), 0.0)).astype('float32')
    disagree = both & ~agreeing
    return out.astype('float32'), conf, {'both': int(both.sum()), 'agree': int(agreeing.sum()), 'disagree': int(disagree.sum()),
                                         'holes': int((~(f_ok | b_ok)).sum())}, disagree
