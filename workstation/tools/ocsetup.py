"""Shared helpers for snapshot.py and install.py (stdlib only)."""
import gzip, hashlib, io, json, os, re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MANIFEST = REPO / 'manifest'
INDEX_DIR = MANIFEST / 'index'
HOME_TREE = REPO / 'home'          # text sources, at their path relative to the home directory
SYSTEM_TREE = REPO / 'system'      # files outside the home directory, at their absolute path
BUILD = REPO / '.build'            # packs and scratch output, never committed

GIT_MAX_BYTES = 1 << 20            # larger files go to packs
PACK_MAX_INPUT = 1800 << 20        # uncompressed bytes per pack; a GitHub release asset must stay below 2 GiB
# Directories whose files are dependencies or generated, not source: always packed.
VENDORED = {'node_modules', 'site-packages', 'dist-packages', '__pycache__', 'venv', '.venv', 'counter-venv', '.git'}
# Files git itself would interpret (ignore rules, attributes, submodules): always packed so git stores no surprises.
GIT_SPECIAL = {'.gitignore', '.gitattributes', '.gitmodules', '.git'}


def load_components():
    return json.loads((MANIFEST / 'components.json').read_text())


def glob_regex(pattern):
    """`**` matches across directories, `*` and `?` within one path segment."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith('**', i):
            out.append('.*'); i += 2
        elif c == '*':
            out.append('[^/]*'); i += 1
        elif c == '?':
            out.append('[^/]'); i += 1
        else:
            out.append(re.escape(c)); i += 1
    return re.compile(''.join(out) + r'\Z')


class Matcher:
    def __init__(self, patterns):
        self.rx = [glob_regex(p) for p in patterns]

    def __call__(self, rel):
        return any(r.match(rel) for r in self.rx)


def sha256_file(path, chunk=1 << 20, drop_cache=True, on_chunk=None):
    h = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        while True:
            b = os.read(fd, chunk)
            if not b:
                break
            h.update(b)
            if on_chunk:
                on_chunk(b)
        if drop_cache:
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                pass
    finally:
        os.close(fd)
    return h.hexdigest()


def write_jsonl_gz(path, rows):
    """Deterministic gzip (no name, mtime 0) so an unchanged index produces no git diff."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0, compresslevel=9) as gz:
        for r in rows:
            gz.write((json.dumps(r, ensure_ascii=True, separators=(',', ':'), sort_keys=True) + '\n').encode())
    path.write_bytes(raw.getvalue())


def read_jsonl_gz(path):
    with gzip.open(path, 'rt') as f:
        return [json.loads(line) for line in f if line.strip()]


def load_index():
    """All entries of all components, keyed by component id."""
    out = {}
    for p in sorted(INDEX_DIR.glob('*.jsonl.gz')):
        out[p.name[:-len('.jsonl.gz')]] = read_jsonl_gz(p)
    return out


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def dump_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False) + '\n')


def human(n):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if abs(n) < 1024 or unit == 'TiB':
            return f'{n:.1f} {unit}' if unit != 'B' else f'{n} B'
        n /= 1024
