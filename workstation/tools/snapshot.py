#!/usr/bin/env python3
"""Capture the live OpenCode stack into this repository.

  python3 tools/snapshot.py --tag snapshot-YYYYMMDD-HHMM [--dry-run]

Reads manifest/components.json and writes:
  home/<path>                          text source files (<= 1 MiB, UTF-8, outside vendored dirs), at their path
                                       relative to the home directory
  src/opencode-core/ + SOURCE.json     the OpenCode fork source that built the live binary
  system/<absolute path>               files outside the home directory (/etc units, AppArmor profiles)
  manifest/index/<component>.jsonl.gz  every file, directory and link: mode, mtime, size, sha256, where it is stored
  manifest/omitted.json                paths left out on purpose: secrets and state (never uploaded)
  manifest/docker.json                 container images (stored as blobs), networks, volumes, containers
  manifest/packs.json                  blob packs: asset name, release tag, sha256, size, blobs
  manifest/snapshot.json               when, where, versions, counts and sizes
  .build/packs/*.tar.zst               new packs for the release (git-ignored, uploaded by publish.sh)

Every text file that will leave this machine is scanned for secrets first. A finding that is not waived in
manifest/secret-review.json stops the snapshot before anything is written.
"""
import argparse, datetime, grp, json, os, pwd, re, shutil, socket, stat, subprocess, sys, tarfile, hashlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ocsetup as oc  # noqa: E402

# ---------------------------------------------------------------- secret scan
SECRET_PATTERNS = [
    ('private-key', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\\r|\\n|[\r\n\s"\'+])*[A-Za-z0-9+/=]{40,}')),
    ('github-token', re.compile(r'\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b')),
    ('sk-key', re.compile(r'\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}')),
    ('google-api-key', re.compile(r'\bAIza[0-9A-Za-z_\-]{35}\b')),
    ('google-oauth', re.compile(r'\bya29\.[0-9A-Za-z_\-]{20,}')),
    ('slack-token', re.compile(r'\bxox[abpr]-[0-9A-Za-z\-]{10,}')),
    ('aws-key', re.compile(r'\b(AKIA|ASIA)[0-9A-Z]{16}\b')),
    ('jwt', re.compile(r'\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}')),
    ('bearer-literal', re.compile(r'(?i)\bbearer\s+[A-Za-z0-9_\-\.=]{24,}')),
    ('kv-secret', re.compile(r'''(?i)["']?\b(api[_-]?key|apikey|secret|client[_-]?secret|password|passwd|token|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key)["']?\s*[:=]\s*["']([^"'\s{}$<>%]{12,})["']''')),
    ('env-secret', re.compile(r'(?m)^\s*(?:export\s+)?[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*=["\']?([A-Za-z0-9_\-\.+/=:@]{12,})["\']?\s*$')),
    ('url-credential', re.compile(r'\b[a-z][a-z0-9+.-]*://[A-Za-z0-9._%\-]+:([^/\s@"\'<>{}$:]{6,})@[A-Za-z0-9.\-]+')),
]
PLACEHOLDER = re.compile(r'(?i)(example|placeholder|dummy|fake|fixture|sample|mock|redacted|xxxx|\*\*\*\*|changeme|your[_-]|<|\{env:|\{file:|test|secret123|password123|hunter2|not-a-|notreal)')
# A value that is a constant name, a path, a URL, a template or a code expression is not a credential.
NOT_A_VALUE = re.compile(r'\A(?:[A-Z][A-Z0-9_]+|[/~.][^\s]*|https?:.*|.*\(.*|[a-z_]+(?:\.[a-z_]+)+)\Z')
# Third-party trees (node_modules, venvs) are scanned for unmistakable credentials only.
VENDORED_KINDS = {'private-key', 'github-token', 'google-api-key', 'google-oauth', 'slack-token', 'aws-key'}
NAME_HINT = re.compile(r'(?i)((^|[._-])(token|secret|secrets|credential|credentials|password|passwd|apikey|api[-_]key)([._-]|$)|\.(pem|key|p12|pfx)$|^auth\.json$|^\.env(\..*)?$|^id_(rsa|ed25519|ecdsa)|oauth)')
NOT_SECRET_EXT = ('.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.py', '.pyi', '.md', '.rs', '.go', '.map', '.html',
                  '.css', '.sh', '.ui', '.xdl', '.cpp', '.h', '.hpp', '.c', '.txt', '.svg', '.png', '.jinja')
HEX64 = re.compile(rb'(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])')
TOKEN_FILE = re.compile(r'\A\s*[A-Za-z0-9_\-\.=+]{24,}\s*\Z')
WINDOW = 4000


def scan_text(rel, data, vendored, code=False):
    """Return the kinds of likely secrets in a text file (never the values). Long lines (minified bundles) are scanned
    in overlapping windows, so nothing past the first few thousand characters is skipped."""
    try:
        s = data.decode('utf-8') if isinstance(data, bytes) else data
    except UnicodeDecodeError:
        return []
    patterns = [(k, rx) for k, rx in SECRET_PATTERNS if not vendored or k in VENDORED_KINDS]
    kinds = set()
    for line in s.splitlines():
        for start in range(0, max(len(line), 1), WINDOW - 200):
            chunk = line[start:start + WINDOW]
            for kind, rx in patterns:
                if kind in kinds:
                    continue
                m = rx.search(chunk)
                if m and kind in ('kv-secret', 'env-secret', 'url-credential'):
                    value = m.group(m.lastindex or 0)
                    if PLACEHOLDER.search(m.group(0)) or NOT_A_VALUE.match(value):
                        continue
                if m:
                    kinds.add(kind)
            if len(line) <= WINDOW:
                break
    if 'private-key' not in kinds and '-----BEGIN' in s:  # key body on the following lines of a PEM file
        if re.search(r'-----BEGIN [A-Z ]*PRIVATE KEY-----\s*\n(?:[A-Za-z0-9+/=]{40,}\s*\n){2,}', s):
            kinds.add('private-key')
    if not vendored and not code:
        base = rel.rsplit('/', 1)[-1]
        if NAME_HINT.search(base) and not base.endswith(NOT_SECRET_EXT):
            kinds.add('name-hint')
        if len(s) < 600 and TOKEN_FILE.match(s) and not re.search(r'(?i)(^|[._-])(digest|sha[0-9]*|hash|checksum|version|lock|id)([._-]|$)', base):
            kinds.add('bare-token-file')
    return sorted(kinds)


def scan_large(rel, path, vendored):
    """Stream-scan a large text file (over 4 MiB), e.g. release manifests."""
    kinds = set()
    with open(path, 'rb') as f:
        head = f.read(8192)
        if b'\0' in head:
            return []
        f.seek(0)
        while True:
            block = f.read(8 << 20)
            if not block:
                break
            nl = block.rfind(b'\n')
            if nl >= 0 and len(block) == 8 << 20:
                f.seek(nl + 1 - len(block), 1)
                block = block[:nl + 1]
            kinds.update(scan_text(rel, block.decode('utf-8', 'replace'), vendored, code=True))
    return sorted(kinds)


SECRET_FIELD = re.compile(r'(^|_)(pass|password|passwd|pwd|token|secret|apikey|credential|credentials|cookie|bearer|dsn|'
                          r'(api|access|private|secret|signing|client|master|encryption|auth|tenant)_key)(_|$)')
URL_PASSWORD = re.compile(r'://[^:/@\s]+:([^@\s/]+)@')


def secret_field(k):
    return bool(SECRET_FIELD.search(re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(k)).lower().replace('-', '_')))


def entropy(v):
    import math
    n = len(v)
    return -sum(c / n * math.log2(c / n) for c in (v.count(ch) for ch in set(v)))


class KnownSecrets:
    """The actual secret values on this machine (passwords, tokens, keys), collected from the files the snapshot
    leaves out. Any file that contains one of them stops the snapshot; there is no waiver for this. Values are kept
    in memory only and never printed."""

    def __init__(self, home, comps):
        self.values = set()
        roots = [s['path'] for s in comps.get('secrets', [])]
        for comp in comps['components']:
            roots += [g for g in comp.get('secret', []) if not any(ch in g for ch in '*?')]
        for r in roots:
            for f in self._files(Path(home) / r):
                self._from_text(f.read_bytes().decode('utf-8', 'replace'), whole=True)
        # state files whose name says they hold a credential (tokens, credential.json, secrets/...)
        for s in comps.get('state', []):
            if s['path'].startswith('.local/state/'):
                for f in self._files(Path(home) / s['path']):
                    rel = str(f.relative_to(home))
                    if NAME_HINT.search(f.name) or '/secrets/' in rel:
                        self._from_text(f.read_bytes().decode('utf-8', 'replace'), whole=True)
        try:
            tok = subprocess.run(['gh', 'auth', 'token'], capture_output=True, text=True, timeout=10).stdout.strip()
            self._add(tok)
        except (OSError, subprocess.SubprocessError):
            pass
        vals = sorted(self.values, key=len, reverse=True)
        self.encoded = tuple(v.encode() for v in vals)
        self.rx = re.compile(b'|'.join(re.escape(v.encode()) for v in vals)) if vals else None
        self.tail = max((len(v.encode()) for v in vals), default=1) - 1

    @staticmethod
    def _files(p):
        files = [p] if p.is_file() else sorted(x for x in p.rglob('*') if x.is_file()) if p.is_dir() else []
        out = []
        for f in files:
            try:
                if f.stat().st_size <= 256 << 10:
                    out.append(f)
            except OSError:
                pass
        return out

    def _add(self, v):
        v = (v or '').strip().strip('"\'')
        if 12 <= len(v) <= 8192 and '\n' not in v and ' ' not in v and entropy(v) >= 3.0 \
                and not v.startswith(('/', '~', 'http://', 'https://')):
            self.values.add(v)

    def _from_text(self, t, whole=False):
        t = t.strip()
        if whole and '\n' not in t and len(t) < 8192:
            self._add(t)                                   # a bare token file
        for m in URL_PASSWORD.findall(t):
            self._add(m)
        try:
            obj = json.loads(t)
        except ValueError:
            for line in t.splitlines():                    # env files
                if '=' in line and not line.lstrip().startswith('#'):
                    k, v = line.split('=', 1)
                    if secret_field(k.strip().removeprefix('export ').strip()):
                        self._add(v)
            return
        stack = [(None, obj)]
        while stack:
            k, o = stack.pop()
            if isinstance(o, dict):
                stack.extend(o.items())
            elif isinstance(o, list):
                stack.extend((k, x) for x in o)
            elif isinstance(o, str) and k is not None and secret_field(k):
                self._add(o)

    def scan(self, data):
        # Exact byte containment is equivalent to the escaped literal alternation. bytes.find's
        # fast search avoids trying every token at every offset in large native binaries.
        return any(value in data for value in self.encoded)

    def stream(self):
        ks = self

        class S:
            hit, keep = False, b''

            def feed(self, chunk):
                if ks.encoded and not self.hit:
                    buf = self.keep + chunk
                    self.hit = ks.scan(buf)
                    self.keep = buf[-ks.tail:] if ks.tail else b''
        return S()


class Review:
    """manifest/secret-review.json: findings that were looked at and are not secrets."""

    def __init__(self):
        doc = oc.load_json(oc.MANIFEST / 'secret-review.json', {}) or {}
        self.by_sha = {r['sha256']: r for r in doc.get('files', [])}
        self.globs = [(oc.glob_regex(w['glob']), set(w['kinds']), w) for w in doc.get('waivers', [])]

    def waived(self, rel, sha, kinds):
        r = self.by_sha.get(sha)
        if r and set(kinds) <= set(r.get('kinds', [])):
            return True
        rest = set(kinds)
        for rx, ks, _ in self.globs:
            if rx.match(rel):
                rest -= ks
        return not rest


# ---------------------------------------------------------------- walking
class Ctx:
    def __init__(self, home, comps):
        self.home = Path(home)
        self.comps = comps
        self.inodes = {}           # (dev, ino) -> first rel path
        self.blobs = {}            # sha -> (size, absolute source path)
        self.git_files = {}        # rel -> absolute source path
        self.git_meta = {}         # rel -> scanned hash and captured executable bit
        self.omitted = []          # {p, why, t, m}
        self.findings = []         # (rel, sha, kinds)
        self.warnings = []
        self.review = Review()
        self.known = KnownSecrets(home, comps)
        self.leaks = []            # paths that contain a real secret value
        # Repeated immutable release payloads often contain identical dependencies. Every file is still
        # hashed from its current bytes; reuse only this run's content scan, with all classification inputs.
        self.scan_cache = {}
        self.known_cache = {}
        # Relocation: text files that name the home path (or the uid's runtime dir) are marked for install.py.
        hb = re.escape(str(home).encode())
        self.reloc = re.compile(hb + rb'(?![A-Za-z0-9_.-])|/run/user/' + str(os.getuid()).encode() + rb'(?![0-9])')
        self.binary_home = []      # binary files that name the home path: reported, never rewritten
        self.hex_tokens = {}       # rel -> (sha, {64-hex strings in the text})
        self.binary_digests = {}   # small binary files -> {64-hex strings}: a relocated file's digest there is unfixable
        # Publication scrubs (curation.json "scrub"): personal values replaced in what leaves this machine.
        cur = oc.load_json(oc.REPO / 'curation.json', {})
        self.scrubs = [(oc.Matcher([x['glob']]), x) for x in cur.get('scrub', [])]
        self.scrub_shas = {}       # original sha -> published sha
        self.scrubbed = {}         # rel -> published bytes
        self.scrub_log = []
        st = comps.get('state', [])
        self.state_roots = [(s['path'], s.get('except', [])) for s in st if not s['path'].startswith('docker-volume:')]
        self.secret_roots = [s['path'] for s in comps.get('secrets', [])]

    def scrub(self, rel, data):
        out = data
        for match, rule in self.scrubs:
            if not match(rel):
                continue
            if rule['kind'] == 'regex':
                out = re.sub(rule['pattern'].encode(), rule['replace'].encode(), out)
            elif rule['kind'] == 'json-drop-strings':
                obj = json.loads(out)
                rx = re.compile(rule['pattern'])

                def walk(v):
                    if isinstance(v, list):
                        return [walk(x) for x in v if not (isinstance(x, str) and rx.search(x))]
                    if isinstance(v, dict):
                        return {k: walk(x) for k, x in v.items()}
                    return v
                out = (json.dumps(walk(obj), indent=rule.get('indent', 2), ensure_ascii=False) + '\n').encode()
        if out != data:
            self.scrub_shas[hashlib.sha256(data).hexdigest()] = hashlib.sha256(out).hexdigest()
            self.scrubbed[rel] = out
            self.scrub_log.append(rel)
        return out

    def store_scrubbed(self, rel, data):
        d = oc.BUILD / 'scrubbed'
        d.mkdir(parents=True, exist_ok=True)
        path = d / hashlib.sha256(data).hexdigest()
        if not path.exists():
            path.write_bytes(data)
        return path

    @staticmethod
    def _under(rel, root):
        return rel == root or rel.startswith(root + '/')

    def global_state(self, rel):
        for root, exc in self.state_roots:
            if self._under(rel, root) and not any(self._under(rel, e) or self._under(e, rel) for e in exc):
                return True
        return False

    def global_secret(self, rel):
        return any(self._under(rel, r) for r in self.secret_roots)


def is_vendored(rel):
    return any(seg in oc.VENDORED for seg in rel.split('/')[:-1])


def capture_tree(ctx, comp, rows):
    exclude = oc.Matcher(comp.get('exclude', []))
    secret = oc.Matcher(comp.get('secret', []))
    state = oc.Matcher(comp.get('state', []))

    def visit(rel):
        ab = ctx.home / rel
        try:
            st = os.lstat(ab)
        except FileNotFoundError:
            ctx.warnings.append(f'missing: {rel}')
            return
        if exclude(rel):
            return
        kind = 'd' if stat.S_ISDIR(st.st_mode) else 'f' if stat.S_ISREG(st.st_mode) else 'l' if stat.S_ISLNK(st.st_mode) else 'x'
        why = 'secret' if (secret(rel) or ctx.global_secret(rel)) else 'state' if (state(rel) or ctx.global_state(rel)) else None
        if why:
            ctx.omitted.append({'p': rel, 'why': why, 't': kind, 'm': stat.S_IMODE(st.st_mode), 'c': comp['id']})
            return
        base = {'p': rel, 'm': stat.S_IMODE(st.st_mode), 'mt': st.st_mtime_ns}
        if kind == 'd' and base['m'] & (stat.S_ISUID | stat.S_ISGID):
            # install.py never installs setuid/setgid and refuses the whole index if a row has them. On a directory
            # they only choose the group of new entries (here always the user's own), so the directory is recorded
            # without them, visibly. A file with setuid/setgid keeps its mode and still stops the install.
            base['m'] &= ~(stat.S_ISUID | stat.S_ISGID)
            ctx.warnings.append(f'setuid/setgid of a directory not recorded: {rel}')
        if kind == 'd':
            rows.append({**base, 't': 'd'})
            try:
                names = sorted(os.listdir(ab))
            except PermissionError:
                ctx.warnings.append(f'unreadable dir: {rel}')
                return
            for n in names:
                visit(f'{rel}/{n}')
        elif kind == 'l':
            rows.append({**base, 't': 'l', 'l': os.readlink(ab)})
        elif kind == 'f':
            key = (st.st_dev, st.st_ino)
            if st.st_nlink > 1 and key in ctx.inodes:
                first, sha, store, rl = ctx.inodes[key]
                row = {**base, 't': 'h', 'l': first, 'z': st.st_size, 'h': sha, 'k': store}
                if rl:
                    row['rl'] = 1
                rows.append(row)
                return
            try:
                entry = file_entry(ctx, rel, ab, st, base, rows)
            except PermissionError:
                ctx.warnings.append(f'unreadable file: {rel}')
                return
            if st.st_nlink > 1:
                ctx.inodes[key] = (rel, entry['h'], entry['k'], entry.get('rl'))
        else:
            ctx.warnings.append(f'skipped special file: {rel}')

    for p in comp['paths']:
        visit(p)


def file_entry(ctx, rel, ab, st, base, rows):
    vendored = is_vendored(rel)
    name = rel.rsplit('/', 1)[-1]
    small = st.st_size <= 4 << 20
    data = None
    if small:
        with open(ab, 'rb') as f:
            data = f.read()
        if len(data) != st.st_size:
            raise RuntimeError(f'file changed while reading: {rel}')
        scrubbed = ctx.scrub(rel, data)
        if scrubbed != data:
            data = scrubbed
            ab = ctx.store_scrubbed(rel, data)
        sha = hashlib.sha256(data).hexdigest()
        if sha not in ctx.known_cache:
            ctx.known_cache[sha] = ctx.known.scan(data)
        if ctx.known_cache[sha]:
            ctx.leaks.append(rel)
        try:
            fd = os.open(ab, os.O_RDONLY)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(fd)
        except OSError:
            pass
    else:
        stream = ctx.known.stream()
        sha = oc.sha256_file(ab, on_chunk=stream.feed)
        if stream.hit:
            ctx.leaks.append(rel)
    text = data is not None and b'\0' not in data[:8192]
    scan_key = (sha, vendored, name, data is None)
    if scan_key not in ctx.scan_cache:
        if text:
            ctx.scan_cache[scan_key] = scan_text(rel, data, vendored)
        elif data is None and st.st_size <= 256 << 20:
            ctx.scan_cache[scan_key] = scan_large(rel, ab, vendored)
        else:
            ctx.scan_cache[scan_key] = []
    kinds = ctx.scan_cache[scan_key]
    if kinds and not ctx.review.waived(rel, sha, kinds):
        ctx.findings.append((rel, sha, kinds))
    git = (data is not None and st.st_size <= oc.GIT_MAX_BYTES and text and not vendored
           and name not in oc.GIT_SPECIAL and _utf8(data) and _utf8_name(rel))
    size = len(data) if data is not None else st.st_size
    entry = {**base, 't': 'f', 'z': size, 'h': sha, 'k': 'git' if git else 'pack'}
    if data is not None and ctx.reloc.search(data):
        if text and _utf8(data):
            entry['rl'] = 1          # install.py rewrites the home path, uid and user for the installing user
        else:
            ctx.binary_home.append(rel)
    if text and data is not None and HEX64.search(data):
        ctx.hex_tokens[rel] = (sha, set(m.group(0).decode() for m in HEX64.finditer(data)))
    elif data is not None and not text and HEX64.search(data):
        ctx.binary_digests[rel] = set(m.group(0).decode() for m in HEX64.finditer(data))
    rows.append(entry)
    if git:
        ctx.git_files[rel] = ab
        ctx.git_meta[rel] = (sha, bool(st.st_mode & 0o100))
    else:
        ctx.blobs.setdefault(sha, (size, str(ab)))
    return entry


def publish_reseal(ctx, index):
    """Files that record the sha256 of a scrubbed file (release manifests) get the published value, to a fixed point."""
    if not ctx.scrub_shas:
        return
    rows = {}
    for crows in index.values():
        for r in crows:
            if r['t'] in ('f', 'h'):
                rows.setdefault(r['p'], []).append(r)
    for _ in range(32):
        moved = False
        for rel, (sha, tokens) in list(ctx.hex_tokens.items()):
            hit = tokens & set(ctx.scrub_shas)
            if not hit or rel not in rows:
                continue
            first = rows[rel][0]
            data = ctx.scrubbed.get(rel)
            if data is None:
                data = (ctx.home / rel).read_bytes()
            new = data
            for h in hit:
                new = new.replace(h.encode(), ctx.scrub_shas[h].encode())
            if new == data:
                continue
            old_sha, new_sha = first['h'], hashlib.sha256(new).hexdigest()
            ctx.scrubbed[rel] = new
            ctx.scrub_shas[old_sha] = new_sha
            path = ctx.store_scrubbed(rel, new)
            for r in rows[rel]:
                r['h'], r['z'] = new_sha, len(new)
            if rel in ctx.git_files:
                ctx.git_files[rel] = path
                ctx.git_meta[rel] = (new_sha, ctx.git_meta[rel][1])
            else:
                ctx.blobs[new_sha] = (len(new), str(path))
            ctx.hex_tokens[rel] = (new_sha, set(m.group(0).decode() for m in HEX64.finditer(new)))
            ctx.scrub_log.append(rel + ' (resealed)')
            moved = True
        if not moved:
            break
    used = {r['h'] for rs in rows.values() for r in rs}
    for sha in [b for b in ctx.blobs if b not in used]:
        del ctx.blobs[sha]
    print(f'publication scrub: {len(ctx.scrub_log)} files changed for publication')
    for p in ctx.scrub_log[:60]:
        print('  scrubbed:', p)


def mark_seals(ctx, index):
    """A file whose bytes install.py rewrites gets a new sha256. Text files that record that sha256 (release
    manifests, bindings) are marked with `seal`, the hashes they carry, so install.py writes the new values; their own
    hashes change in turn, so this runs to a fixed point. Returns binary files that hold such a digest (not fixable)."""
    rows = {r['p']: r for crows in index.values() for r in crows if r['t'] in ('f', 'h')}
    changing = {r['h'] for r in rows.values() if r.get('rl')}
    while True:
        grown = False
        for rel, (sha, tokens) in ctx.hex_tokens.items():
            hit = tokens & changing
            if not hit:
                continue
            r = rows.get(rel)
            if r is None:
                continue
            want = sorted(hit)
            if r.get('seal') != want:
                r['seal'] = want
                grown = True
            if sha not in changing:
                changing.add(sha)
                grown = True
        if not grown:
            break
    for crows in index.values():
        for r in crows:
            if r['t'] == 'h' and rows.get(r['l'], {}).get('seal'):
                r['seal'] = rows[r['l']]['seal']
    bad = []
    for rel, tokens in ctx.binary_digests.items():
        for h in sorted(tokens & changing)[:1]:
            bad.append(f'{rel} holds the digest of a relocated file ({h[:12]})')
    return bad


def _utf8(data):
    try:
        data.decode('utf-8')
        return True
    except UnicodeDecodeError:
        return False


def _utf8_name(rel):
    try:
        rel.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


# ---------------------------------------------------------------- system, source, docker
def capture_system(ctx, comps):
    rows = []
    for item in comps.get('system', []):
        p = item['path']
        st = os.lstat(p)
        data = Path(p).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if ctx.known.scan(data):
            ctx.leaks.append(p)
        kinds = scan_text(p, data, False)
        if kinds and not ctx.review.waived(p, sha, kinds):
            ctx.findings.append((p, sha, kinds))
        rows.append({'p': p, 't': 'f', 'm': stat.S_IMODE(st.st_mode), 'mt': st.st_mtime_ns, 'z': st.st_size, 'h': sha,
                     'k': 'git', 'owner': pwd.getpwuid(st.st_uid).pw_name, 'group': grp.getgrgid(st.st_gid).gr_name,
                     'note': item.get('note'), 'after': item.get('after'),
                     **({'profile': item['profile']} if item.get('profile') else {})})
    return rows


def capture_source(ctx, comps, home, dry):
    """The core fork source: every tracked and untracked-but-not-ignored file of the worktree."""
    out = {}
    for name, spec in comps.get('source', {}).items():
        wt = home / spec['worktree']
        git = ['git', '-C', str(wt)]
        tracked = '-c' if spec.get('tracked_only') else '-co'
        listing = subprocess.run(git + ['ls-files', tracked, '--exclude-standard', '-z'], check=True,
                                 capture_output=True).stdout.split(b'\0')
        files = sorted(f.decode() for f in listing if f)
        status = subprocess.run(git + ['status', '--porcelain'], check=True, capture_output=True, text=True).stdout
        head = subprocess.run(git + ['rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
        branch = subprocess.run(git + ['rev-parse', '--abbrev-ref', 'HEAD'], check=True, capture_output=True,
                                text=True).stdout.strip()
        dest = oc.REPO / 'src' / name
        total = 0
        rows = []
        for f in files:
            src = wt / f
            if src.is_symlink():
                rows.append((f, 'l', os.readlink(src)))
                continue
            if not src.is_file():
                continue  # deleted in the working tree
            data = src.read_bytes()
            total += len(data)
            if ctx.known.scan(data):
                ctx.leaks.append(f'src/{name}/{f}')
            if len(data) > 95 << 20:
                raise SystemExit(f'source file too large for git: {f}')
            sha = hashlib.sha256(data).hexdigest()
            kinds = scan_text(f'src/{name}/{f}', data, is_vendored(f), code=True) if b'\0' not in data[:8192] else []
            if kinds and not ctx.review.waived(f'src/{name}/{f}', sha, kinds):
                ctx.findings.append((f'src/{name}/{f}', sha, kinds))
            rows.append((f, 'f', (src, sha, bool(src.stat().st_mode & 0o111))))
        out[name] = {'worktree': str(wt), 'branch': branch, 'head': head, 'files': len(files), 'bytes': total,
                     'uncommitted': [ln for ln in status.splitlines()], 'note': spec.get('note')}
        if not dry:
            if dest.exists():
                shutil.rmtree(dest)
            for f, t, v in rows:
                d = dest / f
                d.parent.mkdir(parents=True, exist_ok=True)
                if t == 'l':
                    os.symlink(v, d)
                else:
                    src, expected, executable = v
                    shutil.copyfile(src, d)
                    if oc.sha256_file(d, drop_cache=False) != expected:
                        d.unlink(missing_ok=True)
                        raise SystemExit(f'source file changed since it was scanned: {f}')
                    if executable:
                        os.chmod(d, 0o755)
    return out


def docker_json(*args):
    return json.loads(subprocess.run(['docker', *args], check=True, capture_output=True, text=True).stdout)


def capture_docker(ctx, comps, dry, home):
    spec = comps.get('docker')
    if not spec:
        return None
    out = {'images': [], 'networks': [], 'volumes': [], 'containers': []}
    save_dir = oc.BUILD / 'docker'
    save_dir.mkdir(parents=True, exist_ok=True)
    for image_id in spec['images']:
        info = docker_json('image', 'inspect', image_id)[0]
        tar = save_dir / (image_id.split(':')[1][:16] + '.tar')
        if not dry and not tar.exists():
            subprocess.run(['docker', 'save', '-o', str(tar), image_id], check=True)
        entry = {'id': info['Id'], 'tags': info.get('RepoTags') or [], 'digests': info.get('RepoDigests') or [],
                 'size': info['Size']}
        if tar.exists():
            stream = ctx.known.stream()
            sha = oc.sha256_file(tar, on_chunk=stream.feed)
            if stream.hit:
                ctx.leaks.append(f'docker image {image_id}')
            entry.update({'blob': sha, 'blob_size': tar.stat().st_size})
            ctx.blobs.setdefault(sha, (tar.stat().st_size, str(tar)))
        out['images'].append(entry)
    for name in spec['networks']:
        n = docker_json('network', 'inspect', name)[0]
        out['networks'].append({'name': n['Name'], 'driver': n['Driver'], 'internal': n['Internal'],
                                'ipam': n['IPAM']['Config'], 'options': n.get('Options') or {},
                                'labels': n.get('Labels') or {}, 'enable_ipv6': n.get('EnableIPv6', False)})
    for name in spec['containers']:
        c = docker_json('inspect', name)[0]
        out['containers'].append(container_spec(c, home))
        for m in c['Mounts']:
            if m['Type'] == 'volume' and not any(v['name'] == m['Name'] for v in out['volumes']):
                v = docker_json('volume', 'inspect', m['Name'])[0]
                out['volumes'].append({'name': v['Name'], 'driver': v['Driver'], 'labels': v.get('Labels') or {},
                                       'options': v.get('Options') or {}})
    return out


ENV_FILES = {'engmem-local-pg': '.local/share/engmem-local/engine/pg.env',
             'engmem-local-api': '.local/share/engmem-local/engine/api.env'}


def container_spec(c, home):
    """`docker create` arguments that rebuild this container. The environment comes from its env file (a secret the
    user copies), never from values stored here; the env file must reproduce the container's variables exactly."""
    cfg, hc, name = c['Config'], c['HostConfig'], c['Name'].lstrip('/')
    img = docker_json('image', 'inspect', c['Image'])[0]
    img_env = dict(e.split('=', 1) for e in (img['Config'].get('Env') or []))
    env = dict(e.split('=', 1) for e in cfg['Env'])
    env_file = ENV_FILES[name]
    file_env = {}
    for line in (Path(home) / env_file).read_text().splitlines():
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            file_env[k] = v
    extra = sorted(k for k, v in env.items() if k not in file_env and img_env.get(k) != v)
    differ = sorted(k for k, v in file_env.items() if env.get(k) != v)
    if extra or differ:
        raise SystemExit(f'{name}: env file {env_file} does not reproduce the container environment '
                         f'(extra {extra}, differ {differ})')
    args = ['--name', name]
    for k, v in sorted((cfg.get('Labels') or {}).items()):
        if k not in (img['Config'].get('Labels') or {}):
            args += ['--label', f'{k}={v}']
    args += ['--env-file', '@HOME@/' + env_file]
    if cfg.get('User'):
        args += ['--user', cfg['User']]
    entry_rest = []
    if cfg.get('Entrypoint') and cfg['Entrypoint'] != img['Config'].get('Entrypoint'):
        args += ['--entrypoint', cfg['Entrypoint'][0]]
        entry_rest = cfg['Entrypoint'][1:]
    if cfg.get('StopSignal') and cfg['StopSignal'] != img['Config'].get('StopSignal'):
        args += ['--stop-signal', cfg['StopSignal']]
    net = hc['NetworkMode']
    args += ['--network', net]
    ip = (c['NetworkSettings']['Networks'].get(net, {}).get('IPAMConfig') or {}).get('IPv4Address')
    if ip:
        args += ['--ip', ip]
    if hc.get('Memory'):
        args += ['--memory', str(hc['Memory'])]
    if hc.get('MemorySwap'):
        args += ['--memory-swap', str(hc['MemorySwap'])]
    if hc.get('NanoCpus'):
        args += ['--cpus', str(hc['NanoCpus'] / 1e9)]
    if hc.get('PidsLimit'):
        args += ['--pids-limit', str(hc['PidsLimit'])]
    if hc.get('ReadonlyRootfs'):
        args += ['--read-only']
    for cap in hc.get('CapDrop') or []:
        args += ['--cap-drop', cap]
    for cap in hc.get('CapAdd') or []:
        args += ['--cap-add', cap]
    for so in hc.get('SecurityOpt') or []:
        args += ['--security-opt', so]
    for k, v in (hc.get('Tmpfs') or {}).items():
        args += ['--tmpfs', f'{k}:{v}' if v else k]
    if hc.get('ShmSize') and hc['ShmSize'] != 67108864:
        args += ['--shm-size', str(hc['ShmSize'])]
    if (hc.get('RestartPolicy') or {}).get('Name') not in (None, '', 'no'):
        args += ['--restart', hc['RestartPolicy']['Name']]
    mounts = sorted(c['Mounts'], key=lambda m: m['Destination'])  # docker inspect lists mounts in no stable order
    for m in mounts:
        if m['Type'] == 'volume':
            spec = f"{m['Name']}:{m['Destination']}" + (f":{m['Mode']}" if m.get('Mode') else '')
        else:
            src = m['Source'].replace(str(home), '@HOME@', 1)
            opts = [o for o in [m.get('Mode')] if o]
            if not m.get('RW') and 'ro' not in opts:
                opts.append('ro')
            spec = f"{src}:{m['Destination']}" + (':' + ','.join(opts) if opts else '')
        args += ['-v', spec]
    args.append(c['Image'])
    args += entry_rest
    if cfg.get('Cmd') and (entry_rest or cfg['Cmd'] != img['Config'].get('Cmd')):
        args += cfg['Cmd']
    return {'name': name, 'image': c['Image'], 'env_file': env_file, 'create_args': args,
            'bind_sources': [m['Source'].replace(str(home), '@HOME@', 1) for m in mounts if m['Type'] == 'bind']}


# ---------------------------------------------------------------- closure
def closure_problems(ctx, index, comps, home):
    """Everything the live stack points at must be in the snapshot (or be state, a secret, or explicitly not part of
    this setup): symlink targets, and the home paths opencode.jsonc, cli.json and the systemd units use."""
    captured, dirs, links, parents = set(), set(), {}, set()
    for rows in index.values():
        for r in rows:
            captured.add(r['p'])
            if r['t'] == 'd':
                dirs.add(r['p'])
            if r['t'] == 'l':
                links[r['p']] = os.path.normpath(r['l'] if r['l'].startswith('/') else
                                                 os.path.join(os.path.dirname(f'{home}/{r["p"]}'), r['l']))
            parts = r['p'].split('/')
            parents.update('/'.join(parts[:i]) for i in range(1, len(parts)))
    outside = {o['p'] for o in ctx.omitted}
    outside |= {s['path'] for s in comps.get('state', []) if not s['path'].startswith('docker-volume:')}
    outside |= {s['path'] for s in comps.get('secrets', [])}
    outside |= {a['path'] for a in comps.get('closure_allow', [])}
    # what a state entry excepts is meant to be captured: a release under such an exception is not excused by the state
    # note above it (2026-11-10: the config used opencode-blender/releases/1.6.0 and opencode-video/releases/0.1.1, no
    # component named them, and the check passed because their parents are state)
    carved = [e for s in comps.get('state', []) for e in s.get('except', [])]

    def covered(rel, depth=0):
        if rel in parents or depth > 16:
            return rel in parents        # a directory that holds captured paths
        parts = rel.split('/')
        for i in range(len(parts), 0, -1):
            pre = '/'.join(parts[:i])
            if pre in outside and not any(rel == e or rel.startswith(e + '/') for e in carved if e.startswith(pre + '/')):
                return True
            if pre in links:             # resolve through a captured symlink
                tgt = links[pre]
                if not tgt.startswith(f'{home}/'):
                    return os.path.exists(tgt)
                rest = '/'.join(parts[i:])
                return covered(tgt[len(str(home)) + 1:] + ('/' + rest if rest else ''), depth + 1)
            if pre in captured and (i == len(parts) or pre in dirs):
                return True
        return False

    problems = []
    for cid, rows in index.items():
        if cid == 'system':
            continue
        for r in rows:
            if r['t'] != 'l':
                continue
            tgt = os.path.normpath(r['l'] if r['l'].startswith('/') else os.path.join(os.path.dirname(f'{home}/{r["p"]}'), r['l']))
            if tgt.startswith(f'{home}/') and not covered(tgt[len(str(home)) + 1:]):
                problems.append(f'symlink {r["p"]} -> {tgt} (target not in the snapshot)')
    refs = {}
    for rel in ('.config/opencode/opencode.jsonc', '.config/opencode/cli.json'):
        refs[rel] = re.findall(r'"(' + re.escape(str(home)) + r'/[^"]+)"', strip_jsonc((home / rel).read_text()))
    for r in index.get('systemd', []):
        if r['t'] == 'f':
            text = (home / r['p']).read_text()
            keep = '\n'.join(ln for ln in text.splitlines()
                              if re.match(r'\s*(Exec\w*|Environment\w*|WorkingDirectory|BindPaths|BindReadOnlyPaths|ReadWritePaths)=', ln))
            refs[r['p']] = re.findall(re.escape(str(home)) + r'/[^\s"\':;]+', keep)
    for src, paths in refs.items():
        for p in paths:
            rel = p[len(str(home)) + 1:].rstrip('/')
            if not covered(rel):
                problems.append(f'{src} uses {p} (not in the snapshot)')
    problems.extend(core_capture_problems(index, home))
    return sorted(set(problems))


def core_capture_problems(index, home):
    """State exemptions cannot stand in for restorable bytes of the selected Core."""
    home = Path(home)
    selector = home / '.local/share/opencode-runtime/current'
    release = selector.resolve()
    try:
        relative = release.relative_to(home).as_posix()
    except ValueError:
        return ['live Core release is outside the captured home']
    problems = []
    rows = {}
    for values in index.values():
        for row in values:
            rel = row['p']
            if rel in rows and (rel == '.local/share/opencode-runtime/current' or rel == relative or rel.startswith(relative + '/')):
                problems.append(f'duplicate Core release index path: {rel}')
            rows[rel] = row
    selected = rows.get('.local/share/opencode-runtime/current', {})
    target = selected.get('l', '')
    resolved = os.path.normpath(target if target.startswith('/') else str(selector.parent / target))
    if selected.get('t') != 'l' or resolved != str(release):
        problems.append('live Core selector is not captured with its exact target')
    required = ('libexec/opencode', 'bin/opencode', 'libexec/owner_environment.py',
                'source-binding.json', 'release-manifest.json')
    for name in required:
        rel = relative + '/' + name
        row = rows.get(rel, {})
        if row.get('t') not in ('f', 'h') or row.get('k') not in ('git', 'pack'):
            problems.append(f'live Core required file is not captured: {rel}')
            continue
        try:
            digest = oc.sha256_file(release / name, drop_cache=False)
        except OSError:
            problems.append(f'live Core required file is unreadable: {rel}')
            continue
        if row.get('h') != digest:
            problems.append(f'live Core required file hash differs from captured bytes: {rel}')
    # The selected release can live below a state-exempt work directory. A
    # handful of known entrypoints does not prove the rest of that release was
    # captured. Walk the frozen live release without following symlinks and
    # compare every entry, including files not named by current config text.
    def walk_error(error):
        problems.append(f'live Core release directory unreadable: {error.filename}')
    seen_release = {relative}
    try:
        root_stat = release.lstat()
        root_row = rows.get(relative, {})
        if not stat.S_ISDIR(root_stat.st_mode) or root_row.get('t') != 'd' or root_row.get('m') != stat.S_IMODE(root_stat.st_mode):
            problems.append(f'live Core release root directory or mode differs: {relative}')
    except OSError:
        problems.append(f'live Core release root unreadable: {relative}')
    for current, dirs, files in os.walk(release, followlinks=False, onerror=walk_error):
        for name in dirs + files:
            path = Path(current) / name
            rel = path.relative_to(home).as_posix()
            seen_release.add(rel)
            row = rows.get(rel, {})
            try:
                st = path.lstat()
                if row.get('m') != stat.S_IMODE(st.st_mode):
                    problems.append(f'live Core release mode differs: {rel}')
            except OSError:
                problems.append(f'live Core release entry unreadable: {rel}'); continue
            if path.is_symlink():
                if row.get('t') != 'l' or row.get('l') != os.readlink(path):
                    problems.append(f'live Core release symlink not captured exactly: {rel}')
                try:
                    target = path.resolve(strict=True)
                    target.relative_to(release)
                    if target != release and target.relative_to(home).as_posix() not in rows:
                        problems.append(f'live Core symlink target not captured: {rel}')
                except (OSError, ValueError, RuntimeError):
                    problems.append(f'live Core symlink target missing, cyclic or outside release: {rel}')
            elif path.is_dir():
                if row.get('t') != 'd': problems.append(f'live Core release directory not captured: {rel}')
            elif path.is_file():
                if row.get('t') not in ('f', 'h') or row.get('k') not in ('git', 'pack'):
                    problems.append(f'live Core release file not captured: {rel}')
                else:
                    try: actual_hash = oc.sha256_file(path, drop_cache=False)
                    except OSError:
                        problems.append(f'live Core release file unreadable: {rel}'); continue
                    if row.get('h') != actual_hash:
                        problems.append(f'live Core release file hash differs: {rel}')
                    if row.get('t') == 'h':
                        try:
                            target_rel = Path(row['l'])
                            if target_rel.is_absolute() or '..' in target_rel.parts: raise ValueError('unsafe hardlink target')
                            target = home / target_rel
                            target.relative_to(home)
                            target_row = rows.get(row['l'], {})
                            other = target.lstat()
                            if (row['l'] == rel or target_row.get('t') != 'f' or target_row.get('h') != row.get('h')
                                    or not stat.S_ISREG(other.st_mode) or target.resolve(strict=True) != target
                                    or (st.st_dev, st.st_ino) != (other.st_dev, other.st_ino)):
                                problems.append(f'live Core hardlink identity differs: {rel}')
                        except (KeyError, OSError, TypeError, ValueError):
                            problems.append(f'live Core hardlink target invalid: {rel}')
            else:
                problems.append(f'unsupported live Core release entry: {rel}')
    indexed_release = {rel for rel in rows if rel == relative or rel.startswith(relative + '/')}
    for rel in sorted(indexed_release - seen_release):
        problems.append(f'captured Core release entry missing from live tree: {rel}')
    try:
        binding = oc.load_json(release / 'source-binding.json')
        actual = oc.sha256_file(release / 'libexec/opencode', drop_cache=False)
        if (binding.get('core') or {}).get('binary_sha256') != actual:
            problems.append('live Core source binding does not match the actual ELF')
    except (OSError, ValueError, AttributeError):
        problems.append('live Core source binding or ELF is unavailable')
    return problems


def strip_jsonc(s):
    out, i, n, ins = [], 0, len(s), False
    while i < n:
        c = s[i]
        if ins:
            out.append(c)
            if c == '\\':
                out.append(s[i + 1]); i += 2; continue
            if c == '"':
                ins = False
            i += 1; continue
        if c == '"':
            ins = True; out.append(c); i += 1; continue
        if s.startswith('//', i):
            j = s.find('\n', i); i = n if j < 0 else j; continue
        if s.startswith('/*', i):
            j = s.find('*/', i); i = n if j < 0 else j + 2; continue
        out.append(c); i += 1
    return ''.join(out)


# ---------------------------------------------------------------- packs
def build_packs(ctx, tag, dry):
    packs = oc.load_json(oc.MANIFEST / 'packs.json', {'packs': []})
    known = {b for p in packs['packs'] for b in p['blobs']}
    new = sorted((sha for sha in ctx.blobs if sha not in known), key=lambda s: ctx.blobs[s][1])
    for sha in new:
        if ctx.blobs[sha][0] > oc.PACK_MAX_INPUT:
            raise SystemExit(f'blob larger than one pack: {ctx.blobs[sha][1]}')
    groups, cur, cur_bytes = [], [], 0
    for sha in new:
        size = ctx.blobs[sha][0]
        if cur and cur_bytes + size > oc.PACK_MAX_INPUT:
            groups.append(cur); cur, cur_bytes = [], 0
        cur.append(sha); cur_bytes += size
    if cur:
        groups.append(cur)
    print(f'packs: {len(known)} blobs already published, {len(new)} new blobs in {len(groups)} new packs '
          f'({oc.human(sum(ctx.blobs[s][0] for s in new))} uncompressed)')
    if dry:
        return packs
    out_dir = oc.BUILD / 'packs'
    out_dir.mkdir(parents=True, exist_ok=True)
    for blobs in groups:
        name = 'pack-' + hashlib.sha256('\n'.join(blobs).encode()).hexdigest()[:16] + '.tar.zst'
        dest = out_dir / name
        if not dest.exists():
            write_pack(ctx, blobs, dest)
        packs['packs'].append({'name': name, 'release': tag, 'sha256': oc.sha256_file(dest, drop_cache=False),
                               'size': dest.stat().st_size, 'blobs': blobs})
        print(f'  {name}: {len(blobs)} blobs, {oc.human(dest.stat().st_size)}')
    return packs


class HashingReader:
    def __init__(self, f):
        self.f, self.h = f, hashlib.sha256()

    def read(self, n=-1):
        b = self.f.read(n)
        self.h.update(b)
        return b


def write_pack(ctx, blobs, dest):
    tmp = dest.with_suffix('.partial')
    with open(tmp, 'wb') as out:
        z = subprocess.Popen(['zstd', '-q', '-9', '-T4', '-c'], stdin=subprocess.PIPE, stdout=out)
        with tarfile.open(fileobj=z.stdin, mode='w|', format=tarfile.PAX_FORMAT) as tar:
            for sha in blobs:
                size, src = ctx.blobs[sha]
                ti = tarfile.TarInfo(f'blobs/{sha}')
                ti.size, ti.mode, ti.mtime = size, 0o644, 0
                with open(src, 'rb') as f:
                    r = HashingReader(f)
                    tar.addfile(ti, r)
                    try:
                        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    except OSError:
                        pass
                if r.h.hexdigest() != sha:
                    z.kill()
                    raise SystemExit(f'file changed since it was indexed: {src}')
        z.stdin.close()
        if z.wait() != 0:
            raise SystemExit('zstd failed')
    subprocess.run(['zstd', '-q', '-t', str(tmp)], check=True)
    os.replace(tmp, dest)


# ---------------------------------------------------------------- main
def git_tree_write(ctx):
    if oc.HOME_TREE.exists():
        shutil.rmtree(oc.HOME_TREE)
    for rel, ab in sorted(ctx.git_files.items()):
        d = oc.HOME_TREE / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ab, d)
        expected, executable = ctx.git_meta[rel]
        if oc.sha256_file(d, drop_cache=False) != expected:
            d.unlink(missing_ok=True)
            raise SystemExit(f'git file changed since it was indexed: {rel}')
        os.chmod(d, 0o755 if executable else 0o644)


def system_tree_write(rows):
    if oc.SYSTEM_TREE.exists():
        shutil.rmtree(oc.SYSTEM_TREE)
    for r in rows:
        d = oc.SYSTEM_TREE / r['p'].lstrip('/')
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(r['p'], d)
        if oc.sha256_file(d, drop_cache=False) != r['h']:
            d.unlink(missing_ok=True)
            raise SystemExit(f'system file changed since it was scanned: {r["p"]}')
        os.chmod(d, 0o644)


def core_identity(home):
    sel = Path(home) / '.local/share/opencode-runtime/current'
    rel = os.path.realpath(sel)
    sb = oc.load_json(Path(rel) / 'source-binding.json', {}) or {}
    return {'release': rel.replace(str(home) + '/', ''), 'version': (sb.get('core') or {}).get('version'),
            'binary_sha256': (sb.get('core') or {}).get('binary_sha256')}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tag', required=True, help='release tag for the new packs, e.g. snapshot-20261024')
    ap.add_argument('--dry-run', action='store_true', help='index and scan only; write nothing')
    a = ap.parse_args()

    comps = oc.load_components()
    home = Path(comps['home'])
    if Path.home() != home:
        raise SystemExit(f'run as the user whose home is {home}')
    ctx = Ctx(home, comps)
    index = {}
    for comp in comps['components']:
        rows = []
        capture_tree(ctx, comp, rows)
        index[comp['id']] = rows
        files = [r for r in rows if r['t'] == 'f']
        print(f"{comp['id']:18s} {len(rows):7d} entries  {oc.human(sum(r['z'] for r in files)):>10s}  "
              f"git {sum(1 for r in files if r['k'] == 'git'):6d}  pack {sum(1 for r in files if r['k'] == 'pack'):6d}")
    publish_reseal(ctx, index)
    seal_problems = mark_seals(ctx, index)
    index['system'] = capture_system(ctx, comps)
    source = capture_source(ctx, comps, home, a.dry_run)
    docker = capture_docker(ctx, comps, a.dry_run, home)

    for w in ctx.warnings:
        print('warning:', w)
    print(f'known secret values checked: {len(ctx.known.values)}')
    if ctx.leaks:
        for p in ctx.leaks:
            print('LEAK: contains a real secret value:', p)
        raise SystemExit(f'stopped: {len(ctx.leaks)} files contain real secret values; mark them secret or state '
                         'in manifest/components.json')
    if ctx.findings:
        oc.BUILD.mkdir(exist_ok=True)
        with open(oc.BUILD / 'secret-findings.tsv', 'w') as f:
            for rel, sha, kinds in ctx.findings:
                f.write(f'{rel}\t{sha}\t{",".join(kinds)}\n')
        print(f'{len(ctx.findings)} unreviewed secret findings -> .build/secret-findings.tsv')
        if not a.dry_run:
            raise SystemExit('stopped: review the findings (manifest/secret-review.json or components.json secret/state)')

    print(f'relocation: {sum(1 for rows in index.values() for r in rows if r.get("rl"))} text files name the home '
          f'path; {len(ctx.binary_home)} binary files do (not rewritten)')
    for p in ctx.binary_home[:40]:
        print('  binary names home:', p)
    for p in seal_problems:
        print('SEALED IN BINARY:', p)
    problems = closure_problems(ctx, index, comps, home)
    if problems:
        for p in problems:
            print('NOT CAPTURED:', p)
        raise SystemExit(f'stopped: {len(problems)} references point outside the snapshot; add them to '
                         'manifest/components.json (or to closure_allow if they are deliberately not part of this setup)')
    print('closure: every symlink target and every path the config and units use is in the snapshot')

    git_bytes = sum(os.path.getsize(p) for p in ctx.git_files.values())
    print(f'git: {len(ctx.git_files)} files, {oc.human(git_bytes)}; blobs: {len(ctx.blobs)} unique, '
          f'{oc.human(sum(s for s, _ in ctx.blobs.values()))}; omitted: {len(ctx.omitted)}')
    packs = build_packs(ctx, a.tag, a.dry_run)
    if a.dry_run:
        return

    git_tree_write(ctx)
    system_tree_write(index['system'])
    if oc.INDEX_DIR.exists():
        shutil.rmtree(oc.INDEX_DIR)
    for cid, rows in index.items():
        oc.write_jsonl_gz(oc.INDEX_DIR / f'{cid}.jsonl.gz', sorted(rows, key=lambda r: r['p']))
    oc.dump_json(oc.MANIFEST / 'omitted.json', sorted(ctx.omitted, key=lambda r: r['p']))
    oc.dump_json(oc.MANIFEST / 'docker.json', docker)
    oc.dump_json(oc.MANIFEST / 'packs.json', packs)
    for name, info in source.items():
        oc.dump_json(oc.REPO / 'src' / f'{name}.SOURCE.json', info)
    needed = sorted({p['name'] for p in packs['packs'] if set(p['blobs']) & set(ctx.blobs)})
    oc.dump_json(oc.MANIFEST / 'snapshot.json', {
        'schema': 'opencode-setup/snapshot-v1',
        'tag': a.tag,
        'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
        'host': 'reference-workstation',
        'repo': comps['repo'], 'home': str(home), 'uid': os.getuid(), 'gid': os.getgid(),
        'user': pwd.getpwuid(os.getuid()).pw_name, 'group': grp.getgrgid(os.getgid()).gr_name,
        'os': _os_release(),
        'core': core_identity(home),
        'counts': {cid: len(rows) for cid, rows in index.items()},
        'git_files': len(ctx.git_files), 'git_bytes': git_bytes,
        'blobs': len(ctx.blobs), 'blob_bytes': sum(s for s, _ in ctx.blobs.values()),
        'packs_needed': needed,
        'pack_bytes': sum(p['size'] for p in packs['packs'] if p['name'] in needed),
    })
    print('snapshot written; next: git add -A && git commit, then tools/publish.sh', a.tag)


def _os_release():
    try:
        d = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
        return d.get('PRETTY_NAME', '').strip('"')
    except OSError:
        return ''


if __name__ == '__main__':
    main()
