"""The appearance store: what the shots of the same assets keep of their appearance memory (appearance.Memory), as
versions (2026-11-09, the user: "创建。更新。查询。版本化。冲突检测。缓存失效。回滚。归档。关联 Trace 与 Receipt。不要把它做成一个
只会不断增长的图片文件夹").

A store is a directory (the renderer's --assets):
  store.json        the head version and the budget
  identity.json     uid -> {names, first_seen, source}: every name an object has had (the scene identity contract). An
                    object is found by its uid; a package without uids finds it by name through this map; a memory
                    kept by name is re-keyed once to the uid when a package first brings one
  versions/V.json   a version: per uid an entry (state, what it was observed under, the atlas, the reference crops,
                    the observations, the conflicts). V is the hash of its content and its parent: a version is never
                    edited, an operation makes the next one
  blobs/SHA256      content by hash: atlases, reference crops, observation lists and the original pictures the
                    observations were taken from. Nothing here is written over; the same bytes are kept once
  journal.jsonl     one row per operation (create, import, rekey, commit, update, apply_diff, rollback, archive,
                    restore, confirm, evict) with the head before and after, the uids, why, and who (the shot, its
                    ledger, its memory version): what a shot record or a receipt cites. Each row has the hash of the
                    row before it. The shot's own ledger and checkpoints stay the trace of the shot; this is not a
                    task log
The asset directories kept before the store (<name>-<mesh hash>/asset.json, atlas.npz) are read where they lie and
imported the first time a package asks for the object.

A shot takes a checkout (the entries of its package's objects as files, frozen: a resumed run starts from the same),
primes its Memory from it and commits the Memory when it is done. An entry is bound to the scene snapshot it was
observed under; a package with another snapshot does not get it (STALE_MEMORY) until the scene diff between the two
has been applied: reuse rebinds it, review marks it, invalidate takes it out of use.

Growth is bounded by a budget (store.json: versions kept, bytes). evict() says what goes first.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import time

import numpy as np

from .appearance import ATLAS, NO_OBSERVATION, PALETTE, PENDING, Atlas, asset_key, mesh_key, sha256_file
from .package import name_uid

SCHEMA = 'opencode.appearance-store/1'
BUDGET = {'versions': 12, 'bytes': 1 << 30}      # a default, not a measurement: `budget` in store.json is the one used
CONFLICTS = 32                                   # conflicts kept per object (the latest; the count is kept whole)
ACTIONS = ('reuse', 'review', 'invalidate')
HEAD = object()                                  # _advance's parent: the head as it is
REFERENCE = ('bin', 'frame', 'view', 'px', 'facing', 'box', 'shot', 'crop', 'original', 'review')


class Refused(Exception):
    """An operation the store did not do: `code` (STALE_MEMORY, NO_VERSION, INCOMPLETE, UNKNOWN, ...) and why."""

    def __init__(self, code, why):
        super().__init__(f'{code}: {why}')
        self.code, self.why = code, why


def canonical(body):
    return json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def action_of(diff, uid):
    """What a scene diff says of an object's appearance: its own verdict (invalidates.appearance), or the contract's
    rule over the object's changes when the diff has none. Returns (action, why, derived)."""
    row = ((diff.get('invalidates') or {}).get('appearance') or {}).get(uid)
    if row and row.get('action') in ACTIONS:
        return row['action'], row.get('why'), False
    changes = ((diff.get('objects') or {}).get(uid) or {}).get('changes') or []
    if 'geometry' in changes or 'deform' in changes:
        return 'invalidate', 'the surface changed: ' + ', '.join(c for c in changes if c in ('geometry', 'deform')), True
    if 'material' in changes:
        return 'review', 'the material changed', True
    return 'reuse', ('only ' + ', '.join(changes) + ' changed') if changes else 'not in the diff', True


class Store:
    def __init__(self, root, create=True):
        self.root = os.path.abspath(root)
        self._held = 0
        if not os.path.exists(self._p('store.json')):
            if not create:
                raise Refused('NO_STORE', f'{self.root} has no store.json')
            with self._lock():
                if not os.path.exists(self._p('store.json')):
                    for d in ('versions', 'blobs'):
                        os.makedirs(self._p(d), exist_ok=True)
                    self._write('store.json', {'schema': SCHEMA, 'head': None, 'budget': dict(BUDGET), 'created': now()})
                    self._journal('create', None, None, [], 'a store for the appearance of assets across shots', None, None)

    # ---- files -----------------------------------------------------------------------------------------------------------
    def _p(self, *parts):
        return os.path.join(self.root, *parts)

    @contextlib.contextmanager
    def _lock(self):
        """One writer at a time (shots of the same assets may end together)."""
        if self._held:
            self._held += 1
            try:
                yield
            finally:
                self._held -= 1
            return
        os.makedirs(self.root, exist_ok=True)
        with open(self._p('.lock'), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self._held = 1
            try:
                yield
            finally:
                self._held = 0
                fcntl.flock(f, fcntl.LOCK_UN)

    def _write(self, name, body):
        p = self._p(name)
        with open(p + '.tmp', 'w') as f:
            json.dump(body, f, indent=1, ensure_ascii=False, sort_keys=True)
        os.replace(p + '.tmp', p)

    def _read(self, name, default=None):
        p = self._p(name)
        if not os.path.exists(p):
            return default
        with open(p) as f:
            return json.load(f)

    def _put(self, data):
        """Bytes into blobs/ under their hash. A blob that is there is not written again."""
        sha = hashlib.sha256(data).hexdigest()
        p = self._p('blobs', sha)
        if not os.path.exists(p):
            with open(p + '.tmp', 'wb') as f:
                f.write(data)
            os.replace(p + '.tmp', p)
        return sha

    def _put_file(self, path):
        with open(path, 'rb') as f:
            return self._put(f.read())

    def _get(self, sha):
        p = self._p('blobs', sha) if sha else None
        if not p or not os.path.exists(p):
            return None
        with open(p, 'rb') as f:
            return f.read()

    def meta(self):
        return self._read('store.json')

    @property
    def head(self):
        return self.meta()['head']

    def version(self, vid=None):
        """A version's body ({version, parent, at, objects}); the head's when vid is None; an empty one before any."""
        vid = vid or self.head
        if vid is None:
            return {'version': None, 'parent': None, 'objects': {}}
        body = self._read(os.path.join('versions', vid + '.json'))
        if body is None:
            raise Refused('NO_VERSION', f'the store has no version {vid} (never made, or evicted: see the journal)')
        return body

    def versions(self):
        """The versions the store has, oldest first."""
        rows = []
        for name in os.listdir(self._p('versions')):
            if name.endswith('.json'):
                body = self._read(os.path.join('versions', name))
                rows.append({'version': body['version'], 'parent': body['parent'], 'at': body['at'], 'made': body.get('made', 0), 'objects': len(body['objects'])})
        return sorted(rows, key=lambda r: (r['made'], r['at'], r['version']))

    def journal(self):
        p = self._p('journal.jsonl')
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(line) for line in f if line.strip()]

    def _journal(self, op, before, after, uids, why, by, detail):
        p = self._p('journal.jsonl')
        last, seq = None, 0
        if os.path.exists(p):
            with open(p, 'rb') as f:
                lines = [line for line in f.read().split(b'\n') if line]
            if lines:
                last, seq = hashlib.sha256(lines[-1]).hexdigest()[:32], len(lines)
        row = {'seq': seq, 'at': now(), 'op': op, 'before': before, 'after': after, 'uids': sorted(uids), 'why': why, 'by': by, 'detail': detail, 'prev': last}
        with open(p, 'ab') as f:
            f.write(canonical(row) + b'\n')
        return row

    def _advance(self, objects, op, uids, why, by, detail=None, parent=HEAD):
        """The next version (its parent: the head, or the version a shot's checkout was made from) and the journal's
        row for the operation. The same content as the head: no new version, and the row says so."""
        head = self.head
        current = self.version(head)['objects']
        parent = head if parent is HEAD else parent
        objects = json.loads(canonical(objects))             # as a version file gives them back
        vid = head if objects == current else hashlib.sha256(canonical({'parent': parent, 'objects': objects})).hexdigest()[:32]
        if vid != head:
            name = os.path.join('versions', vid + '.json')
            if not os.path.exists(self._p(name)):
                self._write(name, {'schema': SCHEMA, 'version': vid, 'parent': parent, 'at': now(), 'made': len(self.journal()), 'objects': objects})
            self._write('store.json', {**self.meta(), 'head': vid})
        row = self._journal(op, head, vid, uids, why, by, {**(detail or {}), **({'unchanged': True} if vid == head else {})} or None)
        return {'store': self.root, 'op': op, 'before': head, 'version': vid, 'changed': vid != head, 'uids': sorted(uids), 'journal': row['seq']}

    # ---- identity --------------------------------------------------------------------------------------------------------
    def identity(self):
        return self._read('identity.json', {})

    def _identify(self, uid, names, source):
        ids = self.identity()
        row = ids.setdefault(uid, {'names': [], 'first_seen': now(), 'source': source})
        row['names'] += [n for n in names if n not in row['names']]
        if source == 'property':
            row['source'] = 'property'
        self._write('identity.json', ids)

    def _resolve(self, pkg, write):
        """The package's objects against the head: name -> {'uid' (the entry's key, None: nothing known), 'identity'
        (how it was found)}. By uid; else by name through the names the entries have had (a memory kept by name is
        re-keyed to the package's uid, once; a package without uids uses the entry where it is); else an asset
        directory kept before the store, imported. write=False only says what would be done."""
        head = self.version()
        objects = dict(head['objects'])
        rows, moved, imported = {}, [], []
        for name, obj in sorted(pkg.objects.items()):
            if not obj.get('id'):
                continue
            uid, source = pkg.uids[name], pkg.uid_source[name]
            if uid in objects:
                rows[name] = {'uid': uid, 'identity': 'uid' if source == 'property' else 'name'}
                continue
            named = sorted(u for u, e in objects.items() if name in e['names'] and (source == 'name' or e['uid_source'] == 'name'))
            if len(named) > 1:
                rows[name] = {'uid': None, 'identity': None, 'code': 'AMBIGUOUS_NAME', 'candidates': named,
                              'why': f'{len(named)} objects in the store have had the name {name}: which of them this is cannot be told without a uid',
                              'do': 'export the package with the scene identity (uids), or archive the entries that are not this object'}
            elif named and source == 'property':
                rows[name] = {'uid': uid, 'identity': 'name, re-keyed to the uid', 'was': named[0]}
                if write:
                    objects[uid] = {**objects.pop(named[0]), 'uid_source': 'property'}
                    moved.append((named[0], uid, name))
            elif named:
                rows[name] = {'uid': named[0], 'identity': 'name (the package has no uids; the entry stays under its own)'}
            elif os.path.exists(self._p(asset_key(obj), 'asset.json')) and obj['id'] in pkg.canon_objects:
                rows[name] = {'uid': uid, 'identity': 'name and mesh (kept before the store, imported)'}
                if write:
                    objects[uid] = self._import(obj, name, source)
                    imported.append(uid)
        if moved:
            ids = self.identity()
            for old, new, name in moved:
                was = ids.pop(old, {'names': [name], 'first_seen': now()})
                ids[new] = {'names': was['names'], 'first_seen': was['first_seen'], 'source': 'property', 'was': old}
            self._write('identity.json', ids)
            self._advance(objects, 'rekey', [new for _, new, _ in moved], 'the package brings uids for objects the memory knew by name',
                          {'package': pkg.root}, {'moved': [{'from': old, 'to': new, 'name': name} for old, new, name in moved]})
        if imported:
            for uid in imported:
                self._identify(uid, objects[uid]['names'], objects[uid]['uid_source'])
            self._advance(objects, 'import', imported, 'asset directories kept before the store', {'package': pkg.root},
                          {'from': [objects[u]['imported_from'] for u in imported]})
        return rows

    def _import(self, obj, name, source):
        root = self._p(asset_key(obj))
        with open(os.path.join(root, 'asset.json')) as f:
            body = json.load(f)
        atlas = Atlas.legacy(np.load(os.path.join(root, 'atlas.npz')))
        refs = []
        for e in body.get('references') or []:
            crop = os.path.join(root, os.path.basename(e['path']))
            if os.path.exists(crop):
                refs.append({**{k: e.get(k) for k in ('bin', 'frame', 'px', 'facing', 'box')}, 'view': None, 'shot': e.get('shot') or body.get('from_package'),
                             'crop': self._put_file(crop), 'original': None})
        return {'names': [name], 'uid_source': source, 'state': 'active', 'character': None, 'shape': {'asset_key': asset_key(obj), 'mesh': mesh_key(obj)},
                'observed_under': {'snapshot_sha256': None, 'object': None, 'package': body.get('from_package')},
                'atlas': self._atlas(atlas, atlas.dump()), 'references': sorted(refs, key=lambda r: r['bin']),
                'observations': {'sha256': None, 'count': 0, 'next': 0, 'not_kept': 0,
                                 'note': 'kept before observations were recorded: the pictures, cameras and confidences behind these cells are not known'},
                'conflicts': [], 'conflicts_total': 0, 'imported_from': os.path.basename(root)}

    def _atlas(self, atlas, data):
        return {'sha256': self._put(data), 'bytes': len(data), 'cells': {str(n): atlas.cells(n) for n in ATLAS}, 'surface': atlas.count()}

    # ---- a shot takes it -------------------------------------------------------------------------------------------------
    @staticmethod
    def usable(entry, pkg, name):
        """Whether a package may use an entry: (use, code, why, what to do, binding)."""
        if entry['state'] == 'invalidated':
            return False, 'INVALIDATED', entry.get('why') or 'invalidated', 'nothing: the shot observes the object anew and that is kept (or roll the store back)', None
        if entry['state'] == 'archived':
            return False, 'ARCHIVED', entry.get('archived_why') or 'archived', 'ops/appearance_memory.py restore STORE UID, if this shot should use it', None
        held, here = entry['observed_under'].get('snapshot_sha256'), pkg.snapshot_sha256
        if held and here:
            if held == here:
                return True, None, None, None, 'snapshot'
            return (False, 'STALE_MEMORY', f'observed under scene snapshot {held[:12]}, the package is {here[:12]}: what changed between them is not known here',
                    f'make the scene diff from {held[:12]} to {here[:12]} with the Blender tool and apply it (ops/appearance_memory.py apply-diff STORE DIFF.json), '
                    'then render again; or render with --no-memory', None)
        mesh = (entry.get('shape') or {}).get('mesh')
        if mesh and mesh != mesh_key(pkg.objects[name]):
            return False, 'SHAPE', 'no scene snapshot on one side, and the mesh is not the size and density the memory was observed on', \
                'export the package with a scene snapshot; the shot observes the object anew', None
        return True, None, None, None, 'snapshot: absent (' + ('the package has none' if not here else 'the memory was kept without one') + '): by identity and mesh'

    def checkout(self, pkg, into):
        """What the store has of the package's objects, as files under `into` (which must not exist): checkout.json,
        and per object used its atlas and reference crops. Imports and re-keys what the package's identity asks for.
        Memory.prime(into) reads it."""
        if os.path.exists(into):
            raise ValueError(f'{into} exists: a checkout is made once (a resumed shot keeps the one it started from)')
        with self._lock():
            rows = self._resolve(pkg, write=True)
            head = self.version()
            body = {'schema': 'opencode.appearance-checkout/1', 'store': self.root, 'version': head['version'], 'package': pkg.root,
                    'snapshot': pkg.snapshot_sha256 or 'absent', 'objects': {}, 'unused': []}
            tmp = f'{into}.tmp-{os.getpid()}'
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp)
            for name, row in rows.items():
                uid = row['uid']
                if uid is None:
                    if row.get('code'):
                        body['unused'].append({'name': name, 'uid': pkg.uids[name], **{k: row[k] for k in ('code', 'why', 'do')}})
                    continue
                entry = head['objects'][uid]
                use, code, why, do, binding = self.usable(entry, pkg, name)
                if not use:
                    body['unused'].append({'name': name, 'uid': uid, 'code': code, 'why': why, 'do': do, 'identity': row['identity']})
                    continue
                data = self._get(entry['atlas']['sha256'])
                if data is None:
                    body['unused'].append({'name': name, 'uid': uid, 'code': 'MISSING', 'why': 'the store does not have the atlas the entry names',
                                           'do': 'ops/appearance_memory.py verify STORE; roll back to a version that is whole', 'identity': row['identity']})
                    continue
                os.makedirs(os.path.join(tmp, uid))
                with open(os.path.join(tmp, uid, 'atlas.bin'), 'wb') as f:
                    f.write(data)
                refs = []
                for r in entry['references']:
                    crop = self._get(r['crop'])
                    if crop is not None:
                        path = f"{uid}/reference-{r['bin']}.png"
                        with open(os.path.join(tmp, path), 'wb') as f:
                            f.write(crop)
                        refs.append({**r, 'path': path})
                body['objects'][name] = {'uid': uid, 'uid_source': entry['uid_source'], 'identity': row['identity'], 'state': entry['state'], 'use': True,
                                         'binding': binding, 'atlas': f'{uid}/atlas.bin', 'atlas_sha256': entry['atlas']['sha256'], 'references': refs,
                                         'observations': entry['observations']['count'], 'entry': entry}
            with open(os.path.join(tmp, 'checkout.json'), 'w') as f:
                json.dump(body, f, indent=1, ensure_ascii=False)
            os.rename(tmp, into)
        return body

    # ---- a shot gives it back -----------------------------------------------------------------------------------------------
    def _original(self, picture):
        """The picture an observation was taken from, into the store when the file still has the hash the observation
        recorded; else the record keeps its path and hash and says the file is not held here."""
        picture = dict(picture or {})
        sha, path = picture.get('sha256'), picture.get('path')
        if not sha:
            return {'path': path, 'sha256': None, 'kept': False, 'why': 'the observation had no file'}
        if os.path.exists(self._p('blobs', sha)):
            return {'path': path, 'sha256': sha, 'kept': True}
        if path and os.path.isfile(path) and sha256_file(path) == sha:
            self._put_file(path)
            return {'path': path, 'sha256': sha, 'kept': True}
        return {'path': path, 'sha256': sha, 'kept': False, 'why': 'the file at the path no longer has this hash' if path and os.path.isfile(path) else 'no file at the path'}

    def _entry(self, memory, oid, name, prior, rows):
        """An object's entry after a shot: what the shot started from (prior: the checkout's entry) and what it
        observed. The shot numbers its observations from 0; the store numbers an object's across shots."""
        pkg, atlas = memory.pkg, memory.atlases[oid]
        prior = prior or {}
        offset = (prior.get('observations') or {}).get('next', 0)

        def views(a):
            out = a.copy()
            held = (a < 0) & (a != NO_OBSERVATION)
            out[held] = -(a[held] + 1)
            out[a >= 0] = a[a >= 0] + offset
            return out
        used = set()
        for L in atlas.levels.values():
            used.update(np.unique(views(L['view'])).tolist())
        for v in atlas.variants.values():
            used.add(int(views(np.array([v['view']], dtype='int32'))[0]))
        refs = []
        for b in sorted(memory.bank.get(name, {})):
            e = memory.bank[name][b]
            if 'crop' in e:                                     # as the store gave it
                ref = {k: e[k] for k in REFERENCE if k in e}
            elif not e.get('path') or not os.path.exists(e['path']):
                continue
            elif e.get('shot'):                                 # from an asset directory kept before the store
                ref = {**{k: e.get(k) for k in ('bin', 'frame', 'px', 'facing', 'box')}, 'view': None, 'shot': e['shot'], 'crop': self._put_file(e['path']), 'original': None}
            else:
                ref = {**{k: e.get(k) for k in ('bin', 'frame', 'px', 'facing', 'box')}, 'view': e['view'] + offset, 'shot': pkg.root,
                       'crop': self._put_file(e['path']), 'original': self._original(e.get('original'))}
            refs.append(ref)
            if ref.get('view') is not None:
                used.add(ref['view'])
        conflicts = list(prior.get('conflicts') or []) + [{**c, 'view': c['view'] + offset, 'shot': pkg.root} for c in memory.conflicts if c['object'] == name]
        total = prior.get('conflicts_total', 0) + sum(c['object'] == name for c in memory.conflicts)
        conflicts = conflicts[-CONFLICTS:]
        used.update(c['view'] for c in conflicts)
        # the observations something still refers to: a cell, a direction's variant, a reference crop, a conflict. One
        # that wrote nothing (the surface was known and it agreed) is counted, not kept
        old = json.loads(self._get((prior.get('observations') or {}).get('sha256')) or b'[]')
        keep = [r for r in old if r['index'] in used]
        new = [{'index': i + offset, **row, 'picture': self._original(row['picture'])} for i, row in rows if i + offset in used]
        dropped = (prior.get('observations') or {}).get('not_kept', 0) + len(old) - len(keep) + len(rows) - len(new)
        under = sum(atlas.count(n)['review'] for n in ATLAS)
        snap = (pkg.snapshot or {}).get('objects', {}).get(pkg.uids[name]) if pkg.snapshot else None
        bound = prior.get('observed_under') or {}
        entry = {'names': list(prior.get('names') or []) + ([] if name in (prior.get('names') or []) else [name]),
                 'uid_source': 'property' if pkg.uid_source[name] == 'property' else prior.get('uid_source') or 'name',
                 'state': 'review' if under else 'active', 'character': oid in pkg.deforming,
                 'shape': {'asset_key': asset_key(pkg.objects[name]), 'mesh': mesh_key(pkg.objects[name])},
                 'observed_under': {'snapshot_sha256': pkg.snapshot_sha256 or bound.get('snapshot_sha256'),
                                    'object': {k: snap.get(k) for k in ('geometry_sha256', 'deform_sha256', 'material_sha256', 'surface')} if snap else bound.get('object'),
                                    'package': pkg.root},
                 'atlas': self._atlas(atlas, atlas.dump(views)), 'references': refs,
                 'observations': {'sha256': self._put(canonical(keep + new)), 'count': len(keep) + len(new), 'next': offset + len(memory.records), 'not_kept': dropped},
                 'conflicts': conflicts, 'conflicts_total': total}
        if under:
            entry['why'] = prior.get('why') or 'part of the surface is under review'
        for k in ('imported_from',):
            if prior.get(k):
                entry[k] = prior[k]
        return entry

    def commit(self, memory, by=None, why=None, op='commit'):
        """A shot's memory into the store: a new version in which every object the shot observed has the entry the
        shot started from plus what it observed; the others are as the head has them. Built from what the shot
        started from, so committing the same shot again makes the same version. If another shot moved the head in
        between, the objects both observed are this shot's (no merge: the other's are in the version before; the
        journal names both). An entry the shot could not use (stale, invalidated, archived) is replaced by what the
        shot observed. Returns {version, before, changed, objects, ...}."""
        pkg = memory.pkg
        with self._lock():
            head = self.head
            objects = dict(self.version(head)['objects'])
            base = (memory.origin or {}).get('version') if memory.origin and memory.origin.get('store') == self.root else head
            touched, replaced = [], []
            for oid in sorted(memory.atlases):
                name = pkg.names[oid]
                rows = memory.observations(name)
                if not rows:
                    continue                                 # known from the store and not seen in this shot: as it was
                state = memory.states.get(name) or {}
                uid = state.get('uid') or pkg.uids[name]
                if not state.get('entry') and uid in objects:
                    replaced.append({'uid': uid, 'state': objects[uid]['state'], 'snapshot': objects[uid]['observed_under'].get('snapshot_sha256')})
                objects[uid] = self._entry(memory, oid, name, state.get('entry'), rows)
                touched.append(uid)
            for uid in touched:
                self._identify(uid, objects[uid]['names'], objects[uid]['uid_source'])
            detail = {'package': pkg.root, 'snapshot': pkg.snapshot_sha256 or 'absent', 'conflicts': len(memory.conflicts)}
            overwrote = None
            if base != head:
                # another shot committed in between. What it wrote of the objects this shot observed too is not merged:
                # this shot's entry stands, the other's stays in the version before (head_was), and both are named
                try:
                    was = self.version(base)['objects']
                    current = self.version(head)['objects']
                    overwrote = sorted(u for u in touched if current.get(u) != was.get(u))
                except Refused:
                    overwrote = sorted(touched)              # the version this shot started from is gone: assume all
                detail.update(base=base, head_was=head, overwrote=overwrote,
                              note='the head moved since this shot took its checkout: objects both observed are this shot\'s')
            if replaced:
                detail['replaced_unused'] = replaced
            out = self._advance(objects, op, touched, why or 'the shot\'s accepted pictures', by, detail, parent=base)
            out.update(objects=len(touched), evicted=self.evict(by=by))
            if overwrote is not None:
                out.update(concurrent={'base': base, 'head_was': head, 'overwrote': overwrote,
                                       'do': f'the other shot\'s entries are in version {head}: rollback has them' if overwrote else None})
        return out

    # ---- lifecycle ----------------------------------------------------------------------------------------------------------
    def _flag(self, entry, review):
        """The entry with its atlas and reference crops put under review, or cleared of everything pending."""
        if not (entry.get('atlas') or {}).get('sha256'):
            return entry
        atlas = Atlas.load(self._get(entry['atlas']['sha256']))
        if review:
            atlas.review()
        else:
            for L in atlas.levels.values():
                L['flag'] &= ~np.uint8(PENDING)
        refs = [{**{k: v for k, v in r.items() if k != 'review'}, **({'review': True} if review else {})} for r in entry['references']]
        return {**entry, 'atlas': self._atlas(atlas, atlas.dump()), 'references': refs}

    def apply_diff(self, diff, by=None):
        """A scene diff (opencode.scene-diff/1) over the entries bound to its `from` snapshot: reuse binds the entry to
        `to`; review binds it and puts it under review (held, recalled as a soft guide, not counted as seen, its crops
        not handed to the model, rewritten by the next accepted picture); invalidate takes it out of use (its content
        stays in the store: a rollback has it). An entry kept without a snapshot takes review and invalidate (the
        cautious side) and is not bound by a reuse. Entries bound to another snapshot and uids the store does not know
        are listed and left. Applying the same diff again changes nothing to the entries it bound."""
        if diff.get('schema') != 'opencode.scene-diff/1':
            raise Refused('NOT_A_DIFF', f"schema {diff.get('schema')!r}, not opencode.scene-diff/1")
        src, dst = diff.get('from'), diff.get('to')
        if not src or not dst:
            raise Refused('NOT_A_DIFF', 'the diff does not say which snapshots it is between')
        with self._lock():
            objects = dict(self.version()['objects'])
            names = {r['uid']: r for r in diff.get('renamed') or []}
            mentioned = set((diff.get('objects') or {})) | set(((diff.get('invalidates') or {}).get('appearance') or {})) | set(names) | set(diff.get('removed') or [])
            applied, other, changed = {}, [], []
            # the same object under another uid (the diff's `rekeyed`: the scene gained or lost uid properties, or an
            # object known by name only was renamed and matched by its geometry): the entry moves to the uid the diff
            # speaks of and takes that uid's verdict. Left under the old uid it would be bound to `to` as unchanged
            moved = []
            for r in diff.get('rekeyed') or []:
                old, new = r.get('from'), r.get('to')
                entry = objects.get(old)
                if not entry or not new or old == new or entry['observed_under'].get('snapshot_sha256') not in (src, None):
                    continue
                if new in objects:
                    other.append({'uid': old, 'names': entry['names'], 'snapshot': entry['observed_under'].get('snapshot_sha256'),
                                  'note': f'the diff says this is {new}, which the store already has: both are left as they are'})
                    mentioned.discard(old)
                    continue
                objects[new] = {**objects.pop(old), 'uid_source': 'name' if new == name_uid(r.get('name') or '') else 'property'}
                moved.append({'from': old, 'to': new, 'name': r.get('name'), 'by': r.get('by')})
            if moved:
                ids = self.identity()
                for m in moved:
                    was = ids.pop(m['from'], {'names': list(objects[m['to']]['names']), 'first_seen': now()})
                    ids[m['to']] = {'names': was['names'], 'first_seen': was['first_seen'], 'source': objects[m['to']]['uid_source'], 'was': m['from']}
                self._write('identity.json', ids)
            kept_apart = {o['uid'] for o in other}
            for uid, entry in sorted(objects.items()):
                bound = entry['observed_under'].get('snapshot_sha256')
                if uid in kept_apart:
                    continue
                if bound not in (src, None):
                    if bound != dst or uid in mentioned:
                        other.append({'uid': uid, 'names': entry['names'], 'snapshot': bound, 'note': 'already at the diff\'s `to`' if bound == dst else
                                      'bound to another snapshot: this diff says nothing about it'})
                    continue
                if bound is None and uid not in mentioned:
                    continue
                action, why, derived = action_of(diff, uid)
                new = dict(entry)
                field = 'was' if entry['state'] == 'archived' else 'state'       # an archived entry comes back as the diff leaves it
                if uid in (diff.get('removed') or []):
                    action, why = 'reuse', 'removed from the scene: kept (archive it if it is not coming back)'
                elif action == 'invalidate' and new.get(field) != 'invalidated':
                    new.update({field: 'invalidated', 'why': why})
                    if field == 'state':
                        new['was'] = entry['state']
                elif action == 'review' and new.get(field) not in ('invalidated',):
                    new = self._flag(new, True)
                    new.update({field: 'review', 'why': why})
                if uid in names and names[uid].get('to') and names[uid]['to'] not in new['names']:
                    new['names'] = new['names'] + [names[uid]['to']]
                    self._identify(uid, new['names'], new['uid_source'])
                if bound == src:
                    new['observed_under'] = {**entry['observed_under'], 'snapshot_sha256': dst}
                applied[uid] = {'names': new['names'], 'action': action, 'why': why, 'derived': derived, 'state': new['state'],
                                'bound': 'to ' + dst[:12] if bound == src else 'not bound (kept without a snapshot)'}
                if new != entry:
                    objects[uid] = new
                    changed.append(uid)
            changed = sorted(set(changed) | {m['to'] for m in moved})
            unknown = sorted(u for u in mentioned if u not in objects)
            out = self._advance(objects, 'apply_diff', changed, f'scene diff {src[:12]} -> {dst[:12]}', by,
                                {'from': src, 'to': dst, 'actions': {u: a['action'] for u, a in applied.items()}, 'unknown': unknown,
                                 'lights': diff.get('lights'), 'world': diff.get('world'), 'camera': diff.get('camera'),
                                 **({'rekeyed': moved} if moved else {})})
            out.update({'from': src, 'to': dst, 'applied': applied, 'unknown': unknown, 'other_snapshot': other, 'rekeyed': moved})
        return out

    def _blobs(self, entry):
        """Every blob an entry needs: sha256 -> what it is."""
        out = {}
        if (entry.get('atlas') or {}).get('sha256'):
            out[entry['atlas']['sha256']] = 'atlas'
        obs = (entry.get('observations') or {}).get('sha256')
        if obs:
            out[obs] = 'observations'
            for r in json.loads(self._get(obs) or b'[]'):
                if (r.get('picture') or {}).get('kept'):
                    out.setdefault(r['picture']['sha256'], 'original')
        for r in entry.get('references') or []:
            out[r['crop']] = 'reference crop'
            if (r.get('original') or {}).get('kept'):
                out[r['original']['sha256']] = 'reference original'
        return out

    def verify(self, vid=None):
        """A version's blobs against their hashes, and the journal's chain."""
        body = self.version(vid)
        missing, corrupt, n = [], [], 0
        for uid, entry in body['objects'].items():
            for sha, kind in self._blobs(entry).items():
                data = self._get(sha)
                n += 1
                if data is None:
                    missing.append({'uid': uid, 'sha256': sha, 'what': kind})
                elif hashlib.sha256(data).hexdigest() != sha:
                    corrupt.append({'uid': uid, 'sha256': sha, 'what': kind})
        p, last, chain = self._p('journal.jsonl'), None, True
        if os.path.exists(p):
            with open(p, 'rb') as f:
                for line in [line for line in f.read().split(b'\n') if line]:
                    chain &= json.loads(line).get('prev') == last
                    last = hashlib.sha256(line).hexdigest()[:32]
        return {'version': body['version'], 'blobs': n, 'missing': missing, 'corrupt': corrupt, 'journal_chain': chain,
                'ok': not missing and not corrupt and chain}

    def rollback(self, vid, why=None, by=None):
        """The head back to a version the store has, after every blob of it has been read and hashed: what comes back
        is byte for byte what the version held. The versions after it stay (a rollback can be rolled back)."""
        with self._lock():
            check = self.verify(vid)
            if check['missing'] or check['corrupt']:
                raise Refused('INCOMPLETE', f"version {vid}: {len(check['missing'])} blobs missing, {len(check['corrupt'])} do not have their hash")
            head = self.head
            self._write('store.json', {**self.meta(), 'head': vid})
            row = self._journal('rollback', head, vid, sorted(self.version(vid)['objects']), why, by, {'verified_blobs': check['blobs']})
        return {'store': self.root, 'op': 'rollback', 'before': head, 'version': vid, 'changed': head != vid, 'verified_blobs': check['blobs'], 'journal': row['seq']}

    def _one(self, key):
        objects = self.version()['objects']
        hits = [u for u, e in objects.items() if u == key or key in e['names']]
        if len(hits) != 1:
            raise Refused('UNKNOWN' if not hits else 'AMBIGUOUS_NAME', f'{key}: {len(hits)} objects in the store')
        return hits[0], dict(objects)

    def archive(self, key, why=None, by=None):
        """An object out of the active set: kept whole, given to no shot, first to go when the store is over budget
        after the invalidated. restore() brings it back as it was."""
        with self._lock():
            uid, objects = self._one(key)
            if objects[uid]['state'] != 'archived':
                objects[uid] = {**objects[uid], 'state': 'archived', 'was': objects[uid]['state'], 'archived_why': why or 'archived'}
            return self._advance(objects, 'archive', [uid], why, by)

    def restore(self, key, why=None, by=None):
        with self._lock():
            uid, objects = self._one(key)
            e = objects[uid]
            if e['state'] not in ('archived', 'invalidated'):
                raise Refused('NOT_ARCHIVED', f"{key} is {e['state']}")
            if e.get('evicted'):
                raise Refused('EVICTED', f'the content of {key} was evicted (journal); a version that still has it can be rolled back to')
            if e['state'] == 'invalidated' and not why:
                raise Refused('INVALIDATED', f"{key} was invalidated ({e.get('why')}): restoring it puts back a surface the scene no longer has; say why")
            new = {k: v for k, v in e.items() if k not in ('was', 'archived_why')}
            new['state'] = e.get('was') or 'active'
            if new['state'] == 'active':
                new.pop('why', None)
            objects[uid] = new
            return self._advance(objects, 'restore', [uid], why, by)

    def confirm(self, key, why=None, by=None):
        """What is pending of an object (under review, unconfirmed) accepted as it is: a person looked."""
        with self._lock():
            uid, objects = self._one(key)
            if objects[uid]['state'] in ('archived', 'invalidated'):
                raise Refused(objects[uid]['state'].upper(), f'{key} is {objects[uid]["state"]}')
            objects[uid] = {k: v for k, v in {**self._flag(objects[uid], False), 'state': 'active'}.items() if k != 'why'}
            return self._advance(objects, 'confirm', [uid], why, by)

    def set_budget(self, versions=None, megabytes=None, by=None):
        with self._lock():
            meta = self.meta()
            budget = {**meta['budget'], **({'versions': int(versions)} if versions else {}), **({'bytes': int(megabytes * (1 << 20))} if megabytes else {})}
            self._write('store.json', {**meta, 'budget': budget})
            if budget != meta['budget']:
                # the budget decides what a later eviction removes: who changed it, and from what, is in the journal
                self._journal('budget', self.head, self.head, [], 'the budget was changed', by, {'from': meta['budget'], 'to': budget})
            return self.evict(by=by)

    # ---- bounded growth ----------------------------------------------------------------------------------------------------
    def size(self):
        return sum(os.path.getsize(os.path.join(d, f)) for sub in ('blobs', 'versions') for d, _, files in os.walk(self._p(sub)) for f in files)

    def _sweep(self):
        """Blobs no version refers to: gone (nothing a version holds is lost by it)."""
        live = set()
        for v in self.versions():
            for entry in self.version(v['version'])['objects'].values():
                live.update(self._blobs(entry))
        n = freed = 0
        for name in os.listdir(self._p('blobs')):
            if name not in live:
                freed += os.path.getsize(self._p('blobs', name))
                os.remove(self._p('blobs', name))
                n += 1
        return n, freed

    def _strip(self, pick, what):
        """A head without the content `pick` chooses (entry -> stripped entry or None), and without the version it
        replaces (the content is only freed when no version has it)."""
        head = self.head
        objects = dict(self.version(head)['objects'])
        hit = []
        for uid, entry in list(objects.items()):
            new = pick(entry)
            if new is not None and new != entry:
                objects[uid] = new
                hit.append(uid)
        if not hit:
            return []
        out = self._advance(objects, 'evict', hit, f'over the byte budget: {what}', None, {'replaces': head})
        if out['changed']:
            os.remove(self._p('versions', head + '.json'))
        return hit

    def evict(self, by=None):
        """Keep the store inside its budget. What goes, in this order, and why:
          1. versions beyond the count, oldest first (the head never): the older a version, the less likely a rollback
             to it; what it shares with kept versions stays
          2. blobs no kept version refers to: nothing is lost
        and, while the store is still over its bytes,
          3. the other versions, oldest first, down to the head alone (rollback is given up before anything in use)
          4. the content of invalidated objects (their surface no longer exists in the scene)
          5. the content of archived objects (someone took them out of use)
          6. the original pictures of observations other than the ones reference crops were cut from: the record
             keeps each one's path and hash (`kept: false`), the store no longer has the bytes
        Never: the atlases and reference crops of objects in use, and the originals of those crops. If that alone is
        over the budget the answer says OVER_BUDGET and nothing more is removed."""
        with self._lock():
            budget = self.meta()['budget']
            head = self.head
            out = {'budget': budget, 'versions_removed': [], 'blobs_removed': 0, 'freed': 0, 'content_dropped': [], 'state': 'ok'}

            def drop(version, why):
                os.remove(self._p('versions', version + '.json'))
                out['versions_removed'].append({'version': version, 'why': why})

            def sweep():
                n, freed = self._sweep()
                out['blobs_removed'] += n
                out['freed'] += freed
            others = [v['version'] for v in self.versions() if v['version'] != head]
            while len(others) + 1 > budget['versions']:
                drop(others.pop(0), f"more than {budget['versions']} versions")
            sweep()
            while self.size() > budget['bytes'] and others:
                drop(others.pop(0), 'over the byte budget')
                sweep()

            def tombstone(state):
                def pick(e):
                    if e['state'] != state or e.get('evicted'):
                        return None
                    return {**e, 'atlas': None, 'references': [], 'observations': {**e['observations'], 'sha256': None, 'count': 0}, 'evicted': True}
                return pick

            def originals(e):
                if e['state'] in ('invalidated', 'archived') or not e['observations'].get('sha256'):
                    return None
                keep = {(r.get('original') or {}).get('sha256') for r in e['references']}
                rows = json.loads(self._get(e['observations']['sha256']))
                new = [{**r, 'picture': {**r['picture'], 'kept': False, 'why': 'evicted: the store was over its byte budget'}}
                       if r['picture'].get('kept') and r['picture']['sha256'] not in keep else r for r in rows]
                return e if new == rows else {**e, 'observations': {**e['observations'], 'sha256': self._put(canonical(new))}}
            for pick, what in ((tombstone('invalidated'), 'the content of invalidated objects'), (tombstone('archived'), 'the content of archived objects'),
                               (originals, 'original pictures that no reference crop was cut from')):
                if self.size() <= budget['bytes']:
                    break
                hit = self._strip(pick, what)
                if hit:
                    out['content_dropped'].append({'what': what, 'uids': hit})
                    sweep()
            out['bytes'] = self.size()
            if out['bytes'] > budget['bytes']:
                out['state'] = 'OVER_BUDGET'
                out['note'] = 'what is left is the atlases, reference crops and their originals of objects in use: raise the budget or archive objects'
            if out['versions_removed'] or out['blobs_removed'] or out['content_dropped']:
                self._journal('evict', head, self.head, [u for c in out['content_dropped'] for u in c['uids']], 'the budget', by,
                              {k: out[k] for k in ('versions_removed', 'blobs_removed', 'freed', 'content_dropped', 'state')})
        return out

    # ---- reading -------------------------------------------------------------------------------------------------------------
    def query(self, key=None, observations=False):
        """Entries of the head by uid or by any name they have had (None: all): state, binding, surface cells by
        confidence, reference crops, conflicts, and (observations=True) every observation's record."""
        rows = {}
        for uid, e in self.version()['objects'].items():
            if key is not None and key != uid and key not in e['names']:
                continue
            row = {'names': e['names'], 'uid_source': e['uid_source'], 'state': e['state'], 'why': e.get('why'), 'observed_under': e['observed_under'],
                   'cells': (e.get('atlas') or {}).get('cells'), 'surface': (e.get('atlas') or {}).get('surface'),
                   'references': [{k: r.get(k) for k in ('bin', 'frame', 'shot', 'crop', 'original', 'review')} for r in e['references']],
                   'observations': {k: e['observations'].get(k) for k in ('count', 'not_kept', 'note')},
                   'conflicts': e.get('conflicts'), 'conflicts_total': e.get('conflicts_total', 0), 'evicted': bool(e.get('evicted'))}
            if observations and e['observations'].get('sha256'):
                row['observations']['rows'] = json.loads(self._get(e['observations']['sha256']))
            rows[uid] = row
        return rows

    def status(self, pkg=None):
        """The store; with a package, what each of its objects would get (nothing is imported or re-keyed here)."""
        meta, versions = self.meta(), self.versions()
        out = {'schema': SCHEMA, 'store': self.root, 'head': meta['head'], 'versions': len(versions), 'bytes': self.size(), 'budget': meta['budget'],
               'journal_rows': len(self.journal()),
               'objects': {uid: {'names': e['names'], 'state': e['state'], 'snapshot': e['observed_under'].get('snapshot_sha256') or 'absent',
                                 'cells': ((e.get('atlas') or {}).get('cells') or {}).get(str(PALETTE)), 'references': len(e['references'])}
                           for uid, e in self.version()['objects'].items()}}
        if pkg is not None:
            objects = self.version()['objects']
            rows = {}
            for name, row in self._resolve(pkg, write=False).items():
                entry = objects.get(row.get('was') or row['uid']) if row['uid'] else None
                if entry is None:
                    rows[name] = {**row, 'use': bool(row['uid']) and 'imported' in (row.get('identity') or '')}
                    continue
                use, code, why, do, binding = self.usable(entry, pkg, name)
                rows[name] = {**row, 'state': entry['state'], 'use': use, **({'binding': binding} if use else {'code': code, 'why': why, 'do': do})}
            out['package'] = {'root': pkg.root, 'snapshot': pkg.snapshot_sha256 or 'absent', 'objects': rows,
                              'unknown': sorted(n for n, o in pkg.objects.items() if o.get('id') and n not in rows)}
        return out
