"""Measurements of pictures against the geometry, shared by the verifier and the reports (numpy only, no PIL).

geometry_edges   lines where the geometry breaks: another object, a depth jump over 2 %, a crease over 30 degrees (the
                 Control Adapter's definition, control_adapter.edges_from)
picture_edges    the strongest 8 % of a picture's gradients, none weaker than a fifth of its strongest edges
silhouettes      per object, the pixels of its outline against other objects and the background: what a picture's
                 edges must be near for the object to be where the geometry puts it
edge_lift        recall of the geometry's edges by the picture's, within a radius, minus the recall of displaced copies
                 of the same picture's edges (its chance level): mission/visual_checks.py's measure, calibrated there on
                 real V100 renders (LIFT 0.09 at a radius of 2 % of the width); at 3 px it asks for pixel alignment,
                 which only a picture carried by the geometry has
"""
import numpy as np

LIFT = 0.09
RADIUS = 0.02
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype='float32')


def luminance(img):
    return img[:, :, :3] @ LUMA if img.ndim == 3 else img


def geometry_edges(pkg, f):
    ids, z, n = pkg.ids(f), pkg.depth(f), pkg.normal(f)
    e = np.zeros(ids.shape, dtype=bool)
    for axis in (0, 1):
        a, b = [slice(None)] * 2, [slice(None)] * 2
        a[axis], b[axis] = slice(1, None), slice(None, -1)
        a, b = tuple(a), tuple(b)
        jump = ids[a] != ids[b]
        za, zb = z[a], z[b]
        fin = np.isfinite(za) & np.isfinite(zb)
        with np.errstate(invalid='ignore'):
            jump |= fin & (np.abs(za - zb) > 0.02 * np.minimum(za, zb))
        jump |= fin & ((n[a] * n[b]).sum(axis=-1) < np.cos(np.radians(30)))
        e[a] |= jump
    return e


def sobel(lum):
    p = np.pad(lum, 1, mode='edge')
    gx = (p[1:-1, 2:] - p[1:-1, :-2]) * 2 + (p[:-2, 2:] - p[:-2, :-2]) + (p[2:, 2:] - p[2:, :-2])
    gy = (p[2:, 1:-1] - p[:-2, 1:-1]) * 2 + (p[2:, :-2] - p[:-2, :-2]) + (p[2:, 2:] - p[:-2, 2:])
    return np.hypot(gx, gy)


def picture_edges(img, keep=0.08, floor=0.2):
    g = sobel(luminance(np.nan_to_num(img)))
    return g >= max(float(np.quantile(g, 1 - keep)), floor * float(np.quantile(g, 0.999)), 1e-3)


def dilate(mask, r):
    out = mask.copy()
    for _ in range(int(r)):
        p = np.pad(out, 1)
        out = p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    return out


def recall(edges, geo, r):
    return float((geo & dilate(edges, r)).sum() / max(geo.sum(), 1))


def displaced(edges):
    h, w = edges.shape
    return [edges[:, ::-1]] + [np.roll(edges, s, axis=1) for s in (w // 8, -w // 8, w // 4, -w // 4)] + \
        [np.roll(edges, s, axis=0) for s in (h // 6, -h // 6)]


def edge_lift(img, geo, radius=None):
    """{'recall', 'chance', 'lift', 'radius_px'} of a picture against geometry edges of the same size."""
    r = radius or max(3, round(RADIUS * geo.shape[1]))
    edges = picture_edges(img)
    got = recall(edges, geo, r)
    chance = float(np.median([recall(e, geo, r) for e in displaced(edges)]))
    return {'recall': round(got, 4), 'chance': round(chance, 4), 'lift': round(got - chance, 4), 'radius_px': int(r)}


def silhouettes(pkg, f, oids, least=60):
    """{name: outline mask} of the given objects in frame f (those with an outline of at least `least` pixels)."""
    ids = pkg.ids(f)
    out = {}
    for oid in oids:
        own = ids == oid
        if not own.any():
            continue
        p = np.pad(own, 1, mode='edge')
        line = own & ~(p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:])
        line[[0, -1], :] = False          # the frame's border is not an outline
        line[:, [0, -1]] = False
        if line.sum() >= least:
            out[pkg.names.get(int(oid), str(oid))] = line
    return out
