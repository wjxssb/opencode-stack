"""A Geometry Package (opencode.geometry-package/1) as arrays for the frame renderer, which only reads it.

Everything comes out at a working size: the package's resolution divided by `scale` (an integer). Depth and object ids
are taken at pixel centres (a value of one surface, never a blend of two); motion vectors are taken the same way and
divided by the scale. Depth is planar, in metres, and infinite where no surface is. Flow is the displacement in
OpenCV pixels (u right, v down) from a pixel of frame f to where its surface is in the previous or next frame, decoded
with the convention the package measured (manifest channels.motion.convention).

canon(f) is each pixel's surface point in its object's own coordinates before deformation: the same value for the same
point of a surface in every frame and from every side. It is the `rest` channel (geopack-1.1.0); a package without it
gives the object's local coordinates for objects that do not deform (from depth, camera and world matrix: the same
numbers the channel holds for them) and nothing for the ones that do (`canon_objects` says which objects have it).
"""
import hashlib
import json
import os
from collections import OrderedDict

import numpy as np

from .imageio import read, read_raw16

NO_HIT = 1e9
DEFORMERS = {'ARMATURE', 'HOOK', 'LATTICE', 'MESH_DEFORM', 'SURFACE_DEFORM', 'CLOTH', 'SOFT_BODY', 'WAVE', 'DISPLACE',
             'SIMPLE_DEFORM', 'CURVE', 'CAST', 'SMOOTH'}


def name_uid(name):
    """The uid of an object that carries none (a package exported before `opencode_uid` existed, or an object without
    the property): the first 32 hex of sha256("name:" + name). It does not survive a rename."""
    return hashlib.sha256(('name:' + name).encode()).hexdigest()[:32]


class Package:
    def __init__(self, root, scale=1, cache_frames=6):
        self.root = os.path.abspath(root)
        self.manifest = self._json('manifest.json')
        if self.manifest.get('schema') != 'opencode.geometry-package/1':
            raise ValueError(f'{root}: not a Geometry Package v1 ({self.manifest.get("schema")})')
        fr = self.manifest['frames']
        self.start, self.end, self.fps = fr['start'], fr['end'], fr['fps']
        self.full_width, self.full_height = self.manifest['resolution']
        self.scale = int(scale)
        if self.full_width % self.scale or self.full_height % self.scale:
            raise ValueError(f'scale {scale} does not divide {self.full_width}x{self.full_height}')
        self.width, self.height = self.full_width // self.scale, self.full_height // self.scale
        conv = self.manifest['channels']['motion']['convention']
        if not conv.get('measured'):
            raise ValueError('the package has no measured motion-vector convention')
        self.readings = {'prev': conv['to_previous'], 'next': conv['to_next']}
        self.cameras = {c['frame']: c for c in self._json('cameras.json')['frames']}
        self.animation = {a['frame']: a['objects'] for a in self._json('animation.json')['frames']}
        self.graph = self._json('scene_graph.json')
        self.names = {int(k): v for k, v in self.graph['id_map'].items()}
        self.objects = {o['name']: o for o in self.graph['objects']}
        self.instance = {o['id']: o['instance_id'] for o in self.graph['objects'] if o['id']}
        self.deforming = {o['id'] for o in self.graph['objects'] if o['id'] and
                          any(m['type'] in DEFORMERS for m in o.get('modifiers') or [])}
        # stable identity: the object's own uid where the scene gave it one, else derived from its name. The integer id
        # above is the ID pass's value: an index inside this package only
        self.uids = {o['name']: o.get('uid') or name_uid(o['name']) for o in self.graph['objects']}
        self.uid_source = {o['name']: (o.get('uid_source') or 'property') if o.get('uid') else 'name' for o in self.graph['objects']}
        # the scene state the package was exported from (scene_snapshot.json); None: exported before snapshots existed
        self.snapshot = self._json('scene_snapshot.json') if os.path.exists(os.path.join(self.root, 'scene_snapshot.json')) else None
        self.snapshot_sha256 = (self.snapshot or {}).get('snapshot_sha256')
        self.has_rest = 'rest' in self.manifest['channels']
        # objects whose pixels have canonical coordinates: all with the rest channel, else the ones that do not deform
        self.canon_objects = {o['id'] for o in self.graph['objects'] if o['id'] and
                              (o.get('rest_coordinates', False) if self.has_rest else o['id'] not in self.deforming)}
        self._cache = OrderedDict()
        self._cache_size = cache_frames * 6

    def _json(self, name):
        with open(os.path.join(self.root, name)) as f:
            return json.load(f)

    @property
    def frames(self):
        return list(range(self.start, self.end + 1))

    def _get(self, key, load):
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        value = load()
        self._cache[key] = value
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return value

    def _path(self, channel, f, ext):
        return os.path.join(self.root, 'frames', channel, f'{f:04d}{ext}')

    def _centres(self, a):
        s = self.scale
        return a if s == 1 else a[s // 2::s, s // 2::s]

    def depth(self, f):
        def load():
            z = self._centres(read(self._path('depth', f, '.exr'))[:, :, 0])
            return np.where(z >= NO_HIT, np.inf, z).astype('float32')
        return self._get(('depth', f), load)

    def ids(self, f):
        return self._get(('ids', f), lambda: self._centres(read_raw16(self._path('object_id', f, '.png'))))

    def normal(self, f):
        return self._get(('normal', f), lambda: self._centres(read(self._path('normal', f, '.exr'))[:, :, :3]))

    def canon(self, f):
        """(H, W, 3) canonical coordinates of each pixel's surface point; NaN where there is no surface or no account."""
        def load():
            ids = self.ids(f)
            if self.has_rest:
                c = self._centres(read(self._path('rest', f, '.exr'))[:, :, :3]).astype('float32')
                return np.where(np.isin(ids, sorted(self.canon_objects))[:, :, None], c, np.nan).astype('float32')
            # the depth of a working pixel is the sample at one full-size pixel (_centres): the ray is that pixel's
            z = self.depth(f).astype('float64')
            c, s = self.cameras[f], self.scale
            gx, gy = np.meshgrid(np.arange(self.width) * s + (s // 2 if s > 1 else 0), np.arange(self.height) * s + (s // 2 if s > 1 else 0))
            c2w = np.linalg.inv(self.w2c(f))
            world = np.stack([(gx - c['cx']) / c['fx'], (gy - c['cy']) / c['fy'], np.ones(z.shape)], axis=-1) * np.where(np.isfinite(z), z, 0)[:, :, None]
            world = world @ c2w[:3, :3].T + c2w[:3, 3]
            out = np.full(world.shape, np.nan, dtype='float32')
            for oid in np.unique(ids):
                entry = self.animation[f].get(self.names.get(int(oid)))
                if int(oid) not in self.canon_objects or not entry:
                    continue
                sel = (ids == oid) & np.isfinite(z)
                inv = np.linalg.inv(np.array(entry['matrix_world'], dtype='float64'))
                out[sel] = world[sel] @ inv[:3, :3].T + inv[:3, 3]
            return out
        return self._get(('canon', f), load)

    def clay(self, f):
        """The clay picture at the working size, averaged over each block (a picture, not data)."""
        def load():
            c = read(self._path('clay', f, '.png'), 3)
            s = self.scale
            return c if s == 1 else c.reshape(self.height, s, self.width, s, 3).mean(axis=(1, 3))
        return self._get(('clay', f), load)

    def flow(self, f, direction):
        """Displacement (H, W, 2) from frame f's pixels to their surface in the previous ('prev') or next ('next') frame."""
        def load():
            m = self._centres(read(self._path('motion', f, '.exr')))
            r = self.readings[direction]
            i, j = 'XYZW'.index(r['pair'][0]), 'XYZW'.index(r['pair'][1])
            return (np.stack([r['sign_x'] * m[:, :, i], r['sign_y'] * m[:, :, j]], axis=-1) / self.scale).astype('float32')
        return self._get(('flow', f, direction), load)

    def K(self, f):
        """OpenCV intrinsics at the working size (pixel centres at integers)."""
        c = self.cameras[f]
        s = self.scale
        return np.array([[c['fx'] / s, 0, (c['cx'] + 0.5) / s - 0.5], [0, c['fy'] / s, (c['cy'] + 0.5) / s - 0.5], [0, 0, 1]], dtype='float64')

    def w2c(self, f):
        return np.array(self.cameras[f]['world_to_camera_opencv'], dtype='float64')

    def object_static(self, f, g):
        """Object ids whose surface is in the same place in frames f and g: the same world matrix, no deformer."""
        out = set()
        for oid, name in self.names.items():
            if oid in self.deforming:
                continue
            a, b = self.animation[f].get(name), self.animation[g].get(name)
            if a and b and np.allclose(a['matrix_world'], b['matrix_world'], atol=1e-7):
                out.add(oid)
        return out
