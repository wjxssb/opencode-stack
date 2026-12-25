"""Where a session's figures live, how they are named, and what is kept about where each came from.

Figures are files the person sees in the conversation, so they are kept apart from any project: under one data
root, a folder per session. Each folder has `figures.jsonl`, one line per figure (what made it, from what). The
root is bounded: session folders untouched for RETAIN_DAYS go, and the oldest go first past MAX_BYTES.
"""
from __future__ import annotations

import hashlib, json, os, re, shutil, sys, time
from pathlib import Path

RETAIN_DAYS = 30
MAX_BYTES = 4 * 1024 ** 3
SWEEP_EVERY_S = 24 * 3600

MAGIC = (
    (b'\x89PNG\r\n\x1a\n', 'png', 'image/png'),
    (b'\xff\xd8\xff', 'jpg', 'image/jpeg'),
    (b'GIF87a', 'gif', 'image/gif'),
    (b'GIF89a', 'gif', 'image/gif'),
)


class FigureError(ValueError):
    """A sentence the calling model can act on, and which of Core's failure kinds it is: `invalid_arguments` (the
    call itself is wrong), `external` (the web or another host said no), `held` (wait and try again),
    `environment` (something on this machine or the picture host is missing or down)."""

    def __init__(self, message: str, kind: str = 'invalid_arguments', status: int | None = None, line: int | None = None,
                 browser: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.line = line
        # Where a person would look instead when a site will not hand a picture over: {page, picture}.
        self.browser = browser


def missing(given: str, path: Path) -> FigureError:
    """No file at `path`. A media handle reaching the worker as text is one Core did not know: it turns every handle it
    holds into its file before a call runs (seen: a model wrote a 32-character handle of its own for a screenshot whose
    handle was 12 characters, tried it twice, and fell back to a blurrier picture)."""
    if given.strip().startswith('media:'):
        return FigureError(f'No picture has the handle {given.strip()}: a handle is "media:" and the 12 characters the tool '
                           'result wrote under its picture ("lossless original (…): media:…", or "media kept: … ⇒ media:…"); '
                           'copy it from there. figure_add with no source lists the pictures this session has.')
    return FigureError(f'No file at {path}.')


def root() -> Path:
    return Path(os.environ.get('OPENCODE_FIGURES_ROOT') or Path.home() / '.local/share/opencode-figures')


def sniff(data: bytes) -> tuple[str, str] | None:
    """(extension, mime) of a picture the terminal can draw, from its first bytes; None for anything else."""
    for magic, ext, mime in MAGIC:
        if data.startswith(magic):
            return ext, mime
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp', 'image/webp'
    return None


def session_dir(session: str) -> Path:
    """A session's folder: eight letters derived from its id. A model writes these paths into the answer by hand,
    and it garbles long random strings (a 30-character session id lost four characters in the middle); eight
    hex letters it copies reliably, and they still tell sessions apart."""
    name = hashlib.sha256((session or 'no-session').encode()).hexdigest()[:8]
    folder = root() / 'sessions' / name
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def slug(name: str | None, fallback: str) -> str:
    text = re.sub(r'[^A-Za-z0-9]+', '-', name or '').strip('-').lower()[:40]
    return text or fallback


def new_path(session: str, name: str | None, ext: str, fallback: str = 'figure', folder: bool = False) -> Path:
    """`NN-name.ext`, numbered in the order the session made its figures, and reserved: the file (empty) or, with
    `folder`, the directory `NN-name` exists when this returns, so two calls at once never get the same name.
    A caller that then fails gives the name back with `discard`."""
    base = session_dir(session)
    # A picture named by a content hash (the user's attachment in the media archive) has no name worth keeping.
    label = slug(None if re.fullmatch(r'[0-9a-f]{16,64}', name or '') else name, fallback)
    taken = [int(match.group(1)) for entry in base.iterdir() if (match := re.match(r'(\d+)-', entry.name))]
    number = max(taken, default=0) + 1
    while True:
        path = base / (f'{number:02d}-{label}' if folder else f'{number:02d}-{label}.{ext}')
        try:
            if any(entry.name.startswith(f'{number:02d}-') for entry in base.iterdir()):
                raise FileExistsError(path)
            if folder:
                path.mkdir()
            else:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return path
        except FileExistsError:
            number += 1


def discard(path: Path) -> None:
    """Give back a reserved name nothing was written to."""
    try:
        if path.is_dir():
            path.rmdir()
        elif path.is_file() and path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass


def record(session: str, path: Path, kind: str, **facts) -> None:
    entry = {'file': path.name, 'kind': kind, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **{k: v for k, v in facts.items() if v is not None}}
    with open(session_dir(session) / 'figures.jsonl', 'a', encoding='utf-8') as log:
        log.write(json.dumps(entry, ensure_ascii=False) + '\n')
    if facts.get('faults') and is_picture(path):
        mark_faulty(path, int(facts['faults']))


PICTURES = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg')


def is_picture(path) -> bool:
    """A verdict goes with a picture's bytes (the same picture, wherever it goes); anything else (an explainer's manifest: two renders
    can write the same one over different frames) keeps its verdict in its own record (review codex-18, finding 2)."""
    return Path(path).suffix.lower() in PICTURES


# What was found wrong with a picture goes with its bytes, wherever they go: a copy brought in again by any path, a frame of a render
# taken out of its folder, the original kept for a before/after. Every place that would offer a picture for the answer asks
# faults_of(its bytes) at that moment (reviews codex-8 and codex-9: each route that kept only a record of its own lost the verdict).
# The latest check of exactly these bytes decides: a frame found wrong as part of a render that was wrong elsewhere is cleared when a
# render checks the same bytes and finds nothing (review codex-16, finding 2: the worst verdict ever given held for good). Only a
# check clears; a route that only shows a picture never calls this with 0.
def mark_faulty(path: Path, faults: int) -> None:
    if Path(path).is_file():
        mark_bytes(Path(path).read_bytes(), faults)


def mark_bytes(data: bytes, faults: int) -> None:
    if not data or (not faults and not faults_of(data)):
        return  # a clean verdict is written only where it clears a fault
    with open(root() / 'faults.jsonl', 'a', encoding='utf-8') as log:
        log.write(json.dumps({'sha256': hashlib.sha256(data).hexdigest(), 'faults': int(faults or 0)}) + '\n')


def verdict_at(path) -> int | None:
    """verdict_of the bytes a file holds now; None for no file."""
    try:
        return verdict_of(Path(path).read_bytes())
    except OSError:
        return None


def faults_at(path) -> int:
    """faults_of the bytes a file holds now; 0 for no file."""
    try:
        return faults_of(Path(path).read_bytes())
    except OSError:
        return 0


def faults_of(data: bytes) -> int:
    """How many faults the latest check of a picture of exactly these bytes found here; 0 if none or never checked here."""
    return verdict_of(data) or 0


def verdict_of(data: bytes) -> int | None:
    """The latest verdict on exactly these bytes, None if no check of them found a fault here (a clean verdict is written only
    where it clears one)."""
    try:
        lines = (root() / 'faults.jsonl').read_text(encoding='utf-8').splitlines()
    except OSError:
        return None
    digest = hashlib.sha256(data).hexdigest()
    found = None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get('sha256') == digest:
            found = int(entry.get('faults') or 0)
    return found


def write_atomic(path: Path, data: bytes) -> None:
    temp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temp.write_bytes(data)
    os.replace(temp, path)


def _size(folder: Path) -> int:
    return sum(entry.stat().st_size for entry in folder.rglob('*') if entry.is_file())


def sweep(now: float | None = None, force: bool = False) -> dict:
    """Bound the root. Runs at most once a day unless forced; never touches a folder used in the last hour."""
    now = now or time.time()
    base = root() / 'sessions'
    stamp = root() / '.swept'
    if not base.is_dir():
        return {'removed': 0}
    if not force and stamp.exists() and now - stamp.stat().st_mtime < SWEEP_EVERY_S:
        return {'removed': 0, 'skipped': True}
    cache = root() / 'cache'
    if cache.is_dir():
        for entry in cache.rglob('*'):
            if entry.is_file() and now - entry.stat().st_mtime > RETAIN_DAYS * 86400:
                entry.unlink(missing_ok=True)
    folders = []
    for folder in base.iterdir():
        if folder.is_dir():
            newest = max((entry.stat().st_mtime for entry in folder.rglob('*')), default=folder.stat().st_mtime)
            folders.append((newest, folder, _size(folder)))
    folders.sort()
    total = sum(size for _, _, size in folders)
    removed = 0
    for newest, folder, size in folders:
        old = now - newest > RETAIN_DAYS * 86400
        if not old and (total <= MAX_BYTES or now - newest < 3600):
            continue
        shutil.rmtree(folder, ignore_errors=True)
        total -= size
        removed += 1
    stamp.touch()
    return {'removed': removed, 'bytes': total}


def history(session: str) -> list[dict]:
    """What figures.jsonl says this session made, oldest first."""
    log = session_dir(session) / 'figures.jsonl'
    entries = []
    if log.is_file():
        for line in log.read_text(encoding='utf-8').splitlines():
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    return entries


def keep_original(session: str, path: Path) -> Path:
    """The session's own copy of a picture it did not make (the user's attachment, a file elsewhere): made once per
    content, so a before/after line names a file that stays with the session's figures."""
    path = Path(path)
    folder = session_dir(session)
    if path.parent == folder:
        return path
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    for entry in history(session):
        if entry.get('kind') == 'original' and entry.get('sha256') == digest and (folder / entry['file']).is_file():
            return folder / entry['file']
    kind = sniff(data)
    out = new_path(session, re.sub(r'^\d+-', '', path.stem), kind[0] if kind else path.suffix.lstrip('.') or 'png', 'original')
    write_atomic(out, data)
    record(session, out, 'original', source=str(path), sha256=digest)
    return out


def progress(message: str) -> None:
    """A line the plugin shows on the running call (stderr: stdout carries the one JSON answer)."""
    sys.stderr.write('@progress ' + message.replace('\n', ' ')[:160] + '\n')
    sys.stderr.flush()
