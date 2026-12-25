#!/usr/bin/env python3
"""Derive the runtime closure of the live OpenCode workstation.

Starting from what actually runs (enabled user units and their drop-ins, the OpenCode configuration and the
commands on PATH that belong to the stack), follow every home-relative path that a text file names, resolve
symlinks, and widen each hit to a capture root (a release directory, or the path itself). Repeat over the text
files inside the new roots until nothing new appears.

The result is the set of paths a public snapshot must carry so that a new machine runs the same stack, without
the evidence, history and rollback releases that the private machine-move snapshots also carry.

    python3 -I tools/closure.py --components ../opencode-setup/manifest/components.json --out closure.json
"""
import argparse, json, os, re, stat, sys
from pathlib import Path

HOME = Path.home()
H = str(HOME)

# Home-relative references in text: /home/<user>/x, %h/x, ~/x, $HOME/x, ${HOME}/x, and quoted '.local/...'.
REF = re.compile(
    r'(?:' + re.escape(H) + r'|%h|~|\$HOME|\$\{HOME\})/([A-Za-z0-9._@+\-][^\s"\'`,;:()\[\]{}<>|*?\\]*)'
    r'|["\'](\.(?:local|config|opencode|cache)/[^\s"\'`,;:()\[\]{}<>|*?\\]+)["\']')
VENDORED = {'node_modules', 'site-packages', 'dist-packages', '__pycache__', '.git', '.mypy_cache', '.pytest_cache'}
MAX_TEXT = 1 << 20
# Dated work folders and evidence: followed only when code, a unit or the config names them (provenance
# records in JSON/Markdown name build receipts and evidence that the runtime never reads).
PROVENANCE = re.compile(r'(^|/)(evidence|build-provenance|deliverables)(/|$)|^opencode/work/|^[\w.-]*20[0-9]{6}[\w.-]*(/|$)')
CODEISH = ('.service', '.timer', '.path', '.socket', '.conf', '.jsonc', '.py', '.js', '.mjs', '.cjs', '.ts', '.sh',
           '.desktop', '.toml', '.yaml', '.yml', '.ini', '.env')
BACKUP = re.compile(r'(\.bak|\.before-|\.preimage-|\.replaced-|\.audit-backup-|\.orig$|\.old$|\.stale-|\.prev(ious)?-|\.pre-)')
DOCS = ('.md', '.txt', '.rst', '.html')
COLLECTIONS = ('releases', 'extension', 'versions', 'candidates', 'work')
WANTS_DIRS = ['default.target.wants', 'graphical-session.target.wants', 'timers.target.wants',
              'opencode-browser-private-display.service.wants', 'ai-stack.target.wants']
UNIT_LINKS = re.compile(r'(?m)^\s*(?:Wants|Requires|BindsTo|PartOf|Upholds|Unit|Also|OnFailure)\s*=\s*(.+)$')
UNIT_DIR = '.config/systemd/user'


def rel(p):
    p = os.path.normpath(p)
    return os.path.relpath(p, H) if p.startswith(H + '/') else None


class Closure:
    def __init__(self, comps, skip_units):
        self.comp_roots = sorted({p for c in comps.get('components', []) for p in c.get('paths', [])},
                                 key=len, reverse=True)
        self.state = [s['path'] if isinstance(s, dict) else s for s in comps.get('state', [])]
        self.state_except = [e for s in comps.get('state', []) if isinstance(s, dict) for e in s.get('except', [])]
        self.secret = [s['path'] if isinstance(s, dict) else s for s in comps.get('secrets', [])]
        for c in comps.get('components', []):
            self.secret += c.get('secret', [])
            self.state += c.get('state', [])
        self.skip_units = [re.compile(x) for x in skip_units]
        self.roots = {}          # capture root -> first reason
        self.links = {}          # symlink rel -> target
        self.state_refs = {}     # state/secret rel -> who referenced it
        self.missing = {}        # referenced but absent
        self.scanned = set()
        self.units = set()
        self.skipped_units = set()
        self.broad = {}
        self.provenance = {}
        self.outside = {}
        self.docrefs = {}
        self.files_seen = set()

    # ------------------------------------------------------------------ classification
    def is_private(self, r):
        for e in self.state_except:
            if r == e or r.startswith(e + '/') or e.startswith(r + '/'):
                return False
        for s in self.state + self.secret:
            s = s.rstrip('/')
            if r == s or r.startswith(s + '/'):
                return True
        return False

    def root_for(self, r):
        root = None
        for c in self.comp_roots:
            if r == c or r.startswith(c + '/'):
                root = c
                break
        if root is None:
            parts = r.split('/')
            for i, seg in enumerate(parts[:-2]):
                if seg in ('releases', 'extension', 'versions', 'candidates'):
                    return '/'.join(parts[:i + 2])
            if len(parts) > 5 and parts[:3] == ['.local', 'share', 'opencode-plugins']:
                return '/'.join(parts[:5])
            root = r
        # Narrow a broad component (a whole product folder) to the one release that is referenced.
        tail = r[len(root):].lstrip('/').split('/') if r != root else []
        base = root.split('/')
        for i, seg in enumerate(tail[:-1]):
            if seg in ('releases', 'extension', 'versions', 'candidates'):
                return '/'.join(base + tail[:i + 2])
        return root

    # ------------------------------------------------------------------ walking
    @staticmethod
    def direct(src):
        """A reference made by what is launched directly: a unit, the OpenCode config, a command on PATH."""
        if src is None:
            return True
        r = rel(src) or ''
        return r.startswith((UNIT_DIR + '/', '.config/opencode/', '.local/bin/'))

    def resolve(self, r, why):
        """Follow r component by component; record symlinks inside home; return the final rel or None."""
        parts = r.split('/')
        cur = ''
        for i, seg in enumerate(parts):
            if seg in ('', '.'):
                continue
            nxt = f'{cur}/{seg}' if cur else seg
            ab = os.path.join(H, nxt)
            try:
                st = os.lstat(ab)
            except OSError:
                return None
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(ab)
                full = os.path.normpath(os.path.join(os.path.dirname(ab), target))
                self.links.setdefault(nxt, target)
                if not self.is_private(nxt) and not any(nxt == k or nxt.startswith(k + '/') for k in self.roots):
                    self.roots.setdefault(nxt, why)  # the selector link itself (e.g. releases' `current`)
                t = rel(full)
                if t is None:
                    return nxt  # points outside home: the link itself is the capture
                rest = '/'.join(parts[i + 1:])
                return self.resolve(t + ('/' + rest if rest else ''), why)
            cur = nxt
        return cur

    def add(self, r, why, src=None):
        r = r.rstrip('/').rstrip('.')
        if not r or r.startswith('..'):
            return
        if src is not None and src.endswith(DOCS):
            self.docrefs.setdefault(r, rel(src) or src)  # prose names paths for a reader, not the runtime
            return
        if src is not None and PROVENANCE.search(r):
            base = os.path.basename(src)
            if '/evidence' in '/' + r or not (base.endswith(CODEISH) or '.' not in base):
                self.provenance.setdefault(r, why)
                return
        if src is not None:
            sr = rel(src) or ''
            m1 = re.match(r'(.*/(?:releases|versions))/([^/]+)', sr)
            m2 = re.match(r'(.*/(?:releases|versions))/([^/]+)', r)
            if m1 and m2 and m1.group(1) == m2.group(1) and m1.group(2) != m2.group(2):
                self.provenance.setdefault(r, why)  # a release naming its predecessor (baseline, rollback)
                return
        if r.rsplit('/', 1)[-1] in COLLECTIONS:
            self.broad.setdefault(r, why)
            return
        if self.is_private(r):
            self.state_refs.setdefault(r, why)
            return
        final = self.resolve(r, why)
        if final is None:
            self.missing.setdefault(r, why)
            return
        if self.is_private(final):
            self.state_refs.setdefault(final, why)
            return
        if not any(final == c or final.startswith(c + '/') for c in self.comp_roots):
            if any(c.startswith(final + '/') for c in self.comp_roots):
                self.broad.setdefault(final, why)
            else:
                self.outside.setdefault(final, why)
            if not self.direct(src):
                return
        root = self.root_for(final)
        if self.is_private(root):
            root = final
        if why != 'seed' and root.count('/') < 2 and os.path.isdir(os.path.join(H, root)):
            self.broad.setdefault(root, why)  # e.g. .local/share or a top-level project folder
            return
        for k in list(self.roots):
            if root == k or root.startswith(k + '/'):
                return
        for k in [k for k in self.roots if k.startswith(root + '/')]:
            del self.roots[k]
        self.roots[root] = why

    def add_unit(self, name, why):
        if name in self.units or name in self.skipped_units:
            return
        if any(p.search(name) for p in self.skip_units):
            self.skipped_units.add(name)
            return
        self.units.add(name)
        upath = f'{UNIT_DIR}/{name}'
        ab = os.path.join(H, upath)
        if os.path.lexists(ab):
            self.add(upath, why)
        else:
            tmpl = re.sub(r'@[^.]*\.', '@.', name)
            if tmpl != name and os.path.lexists(os.path.join(H, UNIT_DIR, tmpl)):
                self.add(f'{UNIT_DIR}/{tmpl}', why)
                ab = os.path.join(H, UNIT_DIR, tmpl)
            else:
                self.missing.setdefault(upath, why)
                return
        for d in (name + '.d',):
            if os.path.isdir(os.path.join(H, UNIT_DIR, d)):
                self.add(f'{UNIT_DIR}/{d}', why)
        texts = []
        try:
            texts.append(Path(os.path.realpath(ab)).read_text(errors='replace'))
        except OSError:
            pass
        dd = os.path.join(H, UNIT_DIR, name + '.d')
        if os.path.isdir(dd):
            for f in sorted(os.listdir(dd)):
                try:
                    texts.append(Path(dd, f).read_text(errors='replace'))
                except OSError:
                    pass
        stem, kind = name.rsplit('.', 1)
        if kind in ('timer', 'path', 'socket'):
            self.add_unit(stem + '.service', name)
        if kind == 'target':
            wd = os.path.join(H, UNIT_DIR, name + '.wants')
            if os.path.isdir(wd):
                self.add(f'{UNIT_DIR}/{name}.wants', name)
                for u in sorted(os.listdir(wd)):
                    self.add_unit(u, name)
        for t in texts:
            for m in UNIT_LINKS.finditer(t):
                for u in m.group(1).split():
                    if '.' in u and '%' not in u:
                        self.add_unit(u, name)

    def scan_text(self, ab, why):
        if ab in self.files_seen or BACKUP.search(os.path.basename(ab)):
            return
        r0 = rel(ab) or ''
        if r0.startswith('.local/state/') or ab.endswith(('.log', '.jsonl', '.ndjson', '.tsv', '.csv')):
            return  # history and logs name what once ran, not what runs
        self.files_seen.add(ab)
        try:
            st = os.stat(ab)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_TEXT:
                return
            with open(ab, 'rb') as f:
                data = f.read()
        except OSError:
            return
        if b'\0' in data[:8192]:
            return
        text = data.decode('utf-8', 'replace')
        # comments name rollbacks and history for a reader; the runtime does not follow them
        text = re.sub(r'(?m)^[ \t]*(#(?!!)|//).*$', '', text)
        for m in REF.finditer(text):
            r = m.group(1) or m.group(2)
            r = r.rstrip('.,)\'"')
            # Drop format placeholders and globs.
            r = re.split(r'[$%{]', r, 1)[0].rstrip('/')
            if r.count('/') == 0 and r in ('.local', '.config', '.cache'):
                continue
            self.add(r, why, src=ab)

    def walk_root(self, root):
        ab = os.path.join(H, root)
        if os.path.islink(ab):
            return
        if os.path.isfile(ab):
            self.scan_text(ab, root)
            return
        for dp, dns, fns in os.walk(ab):
            dns[:] = [d for d in dns if d not in VENDORED and not (d in ('lib', 'lib64') and
                      os.path.exists(os.path.join(dp, 'pyvenv.cfg')))]
            rdp = rel(dp) or ''
            dns[:] = [d for d in dns if not self.is_private(f'{rdp}/{d}') and not BACKUP.search(d)]
            for fn in fns:
                if fn.endswith(('.pyc', '.png', '.jpg', '.webp', '.woff2', '.ttf', '.so', '.gz', '.zst')):
                    continue
                self.scan_text(os.path.join(dp, fn), os.path.relpath(os.path.join(dp, fn), H))

    def run(self, seeds, seed_units):
        for w, u in seed_units:
            self.add_unit(u, 'enabled')
            if w and u in self.units:  # the enablement link itself (a symlink in <target>.wants/), not only the unit file
                self.roots.setdefault(f'{UNIT_DIR}/{w}/{u}', 'enablement')
        for s in seeds:
            self.add(s, 'seed')
        while True:
            todo = [r for r in self.roots if r not in self.scanned]
            if not todo:
                break
            for r in todo:
                print(f'  scan {r}', file=sys.stderr, flush=True)
                self.scanned.add(r)
                self.walk_root(r)
                # unit files found by reference pull their own dependencies
                if r.startswith(UNIT_DIR + '/') and r.count('/') == 3 and not r.endswith('.d'):
                    self.add_unit(r.rsplit('/', 1)[1], r)


def du(r):
    ab = os.path.join(H, r)
    total = n = 0
    if os.path.islink(ab) or os.path.isfile(ab):
        try:
            return os.lstat(ab).st_size, 1
        except OSError:
            return 0, 0
    for dp, dns, fns in os.walk(ab):
        for fn in fns:
            try:
                total += os.lstat(os.path.join(dp, fn)).st_size
                n += 1
            except OSError:
                pass
    return total, n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--components', required=True)
    ap.add_argument('--profile', default='profiles.json')
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    comps = json.load(open(a.components))
    prof = json.load(open(a.profile))
    seed_units = []
    for w in WANTS_DIRS:
        d = os.path.join(H, UNIT_DIR, w)
        if os.path.isdir(d):
            for u in sorted(os.listdir(d)):
                seed_units.append((w, u))
    result = {}
    for name, p in prof['profiles'].items():
        cl = Closure(comps, prof['skip_units'] + p.get('skip_units', []))
        units = [(w, u) for w, u in seed_units if re.search(p['units'], u)]
        units += [(None, u) for u in p.get('extra_units', [])]
        cl.run(p.get('seeds', []), units)
        rows = []
        for r in sorted(cl.roots):
            size, n = du(r)
            rows.append({'path': r, 'bytes': size, 'files': n, 'why': cl.roots[r]})
        result[name] = {
            'roots': rows,
            'links': cl.links,
            'units': sorted(cl.units), 'skipped_units': sorted(cl.skipped_units),
            'state_refs': cl.state_refs, 'missing': cl.missing, 'broad': cl.broad, 'provenance': cl.provenance, 'outside': cl.outside, 'docrefs': cl.docrefs,
            'bytes': sum(x['bytes'] for x in rows), 'files': sum(x['files'] for x in rows),
        }
        print(f"{name}: {len(rows)} roots, {result[name]['files']} files, {result[name]['bytes'] / 2**30:.2f} GiB, "
              f"{len(cl.units)} units, {len(cl.state_refs)} state refs, {len(cl.missing)} missing refs")
    json.dump(result, open(a.out, 'w'), indent=1)


if __name__ == '__main__':
    main()
