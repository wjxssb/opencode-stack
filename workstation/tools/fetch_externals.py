#!/usr/bin/env python3
"""Fetch the files that are too large for a pack, from their pinned sources (manifest/externals.json, kind "file").

  python3 -I tools/fetch_externals.py            download what is missing, verify size and sha256, put it in place
  python3 -I tools/fetch_externals.py --check    verify only; change nothing (exit 1 if a file is missing or differs)
  --with PROFILES                                also the entries of these profiles (as for tools/install.py)

A download goes to <name>.part beside its destination and is renamed only after its sha256 matches. A file that is
already there with the right content is left alone; one with other content is reported and not replaced.
"""
import argparse, hashlib, json, os, subprocess, sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--with', dest='with_', default='')
    a = ap.parse_args()
    profiles = set(filter(None, a.with_.split(',')))
    entries = [e for e in json.loads((REPO / 'manifest/externals.json').read_text())['externals']
               if e['kind'] == 'file' and (not e.get('profile') or e['profile'] in profiles)]
    bad = 0
    for entry in entries:
        dest = HOME / entry['path']
        # the destination directory is a real directory below home: nothing is written through a symlink
        if os.path.realpath(dest.parent) != str(dest.parent) or not dest.parent.is_dir():
            print(f'FAILED  {entry["path"]}: {dest.parent} is missing or reached through a symlink (install the snapshot first)')
            bad += 1
            continue
        if dest.is_symlink():
            print(f'FAILED  {entry["path"]}: is a symlink; left as it is')
            bad += 1
            continue
        if dest.exists():
            if dest.stat().st_size == entry['bytes'] and sha256(dest) == entry['sha256']:
                print(f'present {entry["path"]}')
            else:
                print(f'DIFFERS {entry["path"]}: not the pinned file; left as it is')
                bad += 1
            continue
        if a.check:
            print(f'MISSING {entry["path"]} ({entry["bytes"] / 2**30:.2f} GiB from {entry["url"]})')
            bad += 1
            continue
        part = dest.with_name(dest.name + '.part')
        print(f'fetching {entry["path"]} ({entry["bytes"] / 2**30:.2f} GiB)')
        done = subprocess.run(['curl', '-sSfL', '--retry', '3', '-C', '-', '-o', str(part), entry['url']])
        if done.returncode or part.stat().st_size != entry['bytes'] or sha256(part) != entry['sha256']:
            print(f'FAILED  {entry["path"]}: the download is incomplete or is not the pinned file; kept as {part.name} to resume')
            bad += 1
            continue
        part.chmod(entry.get('mode', 0o644))
        os.replace(part, dest)
        print(f'fetched {entry["path"]}')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
