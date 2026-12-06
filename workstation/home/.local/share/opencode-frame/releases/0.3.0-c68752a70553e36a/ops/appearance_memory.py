#!/usr/bin/env python3
"""The appearance store of a set of assets (framerender/store.py: the renderer's --assets): what is held of each object,
by which identity, under which scene snapshot; its versions and journal; and its lifecycle. CPU only, no model.

  <python> ops/appearance_memory.py status STORE [--package P [--scale N]]     the store; with a package, what each object would get
  ... query STORE [KEY] [--observations]      entries by uid or by any name they have had
  ... versions STORE | journal STORE | verify STORE [--version V]
  ... apply-diff STORE DIFF.json              a scene diff (opencode.scene-diff/1): reuse binds, review marks, invalidate takes out of use
  ... update STORE PACKAGE FRAME PICTURE [--replace lower|all] [--scale N] [--why TEXT]
                                              a new accepted keyframe over what is held: a new version, the one before stays
  ... rollback STORE VERSION [--why TEXT]     the head back to a version, after hashing every blob of it
  ... archive STORE KEY [--why TEXT] | restore STORE KEY [--why TEXT] | confirm STORE KEY [--why TEXT]
  ... budget STORE [--versions N] [--megabytes M]     set the budget and evict to it (no flags: evict to the one set)
Prints JSON. Exit 0: done; 1: refused (the answer says the code and why); 2: usage.
APPEARANCE_BY (a JSON object in the environment) is added to the journal row's `by`: the job or task that asked.
"""
import argparse
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender.store import Refused, Store  # noqa: E402


def update(store, a, by):
    """A picture of a frame taken in over what the store holds of the objects it shows."""
    import shutil

    from framerender.appearance import Memory, sha256_file
    from framerender.imageio import read
    from framerender.package import Package
    pkg = Package(a.package, scale=a.scale)
    work = tempfile.mkdtemp(prefix='appearance-update-')
    try:
        body = store.checkout(pkg, os.path.join(work, 'primed'))
        if body['unused']:
            # the picture would be kept beside entries the package may not use: say which, and do nothing
            raise Refused(body['unused'][0]['code'], '; '.join(f"{u['name']}: {u['why']} ({u['do']})" for u in body['unused']))
        memory = Memory(pkg, root=os.path.join(work, 'memory'))
        memory.prime(os.path.join(work, 'primed'))
        picture = read(a.picture, 3)
        if picture.shape[:2] != (pkg.height, pkg.width):
            raise Refused('SIZE', f'the picture is {picture.shape[1]}x{picture.shape[0]}, the package at scale {a.scale} is {pkg.width}x{pkg.height}')
        path = os.path.abspath(a.picture)
        record = memory.update(a.frame, picture, replace=a.replace, path=path, sha256=sha256_file(path), provenance={'by': by, 'why': a.why})
        out = store.commit(memory, by=by, why=a.why or f'a new keyframe of frame {a.frame} ({a.replace})', op='update')
        out['objects_seen'] = {name: {k: o.get(k) for k in ('uid', 'cells', 'replaced', 'confidence', 'against_memory')} for name, o in record['objects'].items()}
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='op', required=True)

    def cmd(name, *args):
        p = sub.add_parser(name)
        p.add_argument('store')
        for arg in args:
            p.add_argument(arg)
        return p
    p = cmd('status')
    p.add_argument('--package')
    p.add_argument('--scale', type=int, default=1)
    p = sub.add_parser('query')
    p.add_argument('store')
    p.add_argument('key', nargs='?')
    p.add_argument('--observations', action='store_true')
    cmd('versions')
    cmd('journal')
    cmd('verify').add_argument('--version')
    cmd('apply-diff', 'diff')
    p = cmd('update', 'package')
    p.add_argument('frame', type=int)
    p.add_argument('picture')
    p.add_argument('--replace', choices=('lower', 'all'), default='lower')
    p.add_argument('--scale', type=int, default=1)
    p.add_argument('--why')
    cmd('rollback', 'version').add_argument('--why')
    for name in ('archive', 'restore', 'confirm'):
        cmd(name, 'key').add_argument('--why')
    p = cmd('budget')
    p.add_argument('--versions', type=int)
    p.add_argument('--megabytes', type=float)
    a = ap.parse_args()
    by = {'tool': 'ops/appearance_memory.py', 'op': a.op}
    try:
        # who asked, for the journal: a runtime job, a mission task (APPEARANCE_BY: a JSON object)
        by.update({k: v for k, v in json.loads(os.environ.get('APPEARANCE_BY') or '{}').items() if k not in by})
    except (ValueError, AttributeError):
        pass
    try:
        store = Store(a.store, create=False)
        if a.op == 'status':
            pkg = None
            if a.package:
                from framerender.package import Package
                pkg = Package(a.package, scale=a.scale)
            out = store.status(pkg)
        elif a.op == 'query':
            out = store.query(a.key, observations=a.observations)
            if a.key and not out:
                raise Refused('UNKNOWN', f'{a.key}: no object in the store has this uid or has had this name')
        elif a.op == 'versions':
            out = {'head': store.head, 'versions': store.versions()}
        elif a.op == 'journal':
            out = store.journal()
        elif a.op == 'verify':
            out = store.verify(a.version)
            if not out['ok']:
                print(json.dumps(out, indent=1, ensure_ascii=False))
                return 1
        elif a.op == 'apply-diff':
            with open(a.diff) as f:
                out = store.apply_diff(json.load(f), by={**by, 'diff': os.path.abspath(a.diff)})
        elif a.op == 'update':
            out = update(store, a, by)
        elif a.op == 'rollback':
            out = store.rollback(a.version, why=a.why, by=by)
        elif a.op in ('archive', 'restore', 'confirm'):
            out = getattr(store, a.op)(a.key, why=a.why, by=by)
        else:
            out = store.set_budget(versions=a.versions, megabytes=a.megabytes, by=by)
    except Refused as e:
        print(json.dumps({'refused': e.code, 'why': e.why}, indent=1, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=1, ensure_ascii=False, default=str))
    return 0


sys.exit(main())
