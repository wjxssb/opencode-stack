"""What runs when a version runs, beyond the files of its draft: one identity for what is tested, approved, started and gone back to.

A declared MCP server lives in a project and imports what lies around it, so naming its command names only the first file
(2026-12-14 review: server.py was hashed, the helper.py it imports was not). Its code is therefore copied into the version and run
from there; data beside the code stays where it is, behind links. Mounting the tested bytes over the live ones does not hold: a file
replaced by a rename loses the mount inside a sandbox that runs (measured 2026-12-14).

What it uses that lies elsewhere is copied too, into a store of its own (`freeze`), and run from there: a file by its content, read-only, which nobody
but the kernel writes; a folder as a tree of such files. A change where it came from changes nothing of a version that runs, before, during or after
a call (2026-12-14, fourth review: comparing before and while a call ran let changed code act before anybody saw it):
  files     programs an adapter starts, code reached by an absolute path, and what a program that runs texts as code reads
  folders   installed packages (node_modules, a virtual environment); of somebody's sources (an editable install) the code, the rest behind links
  data      folders beside the code that held none: a program that appears there was never seen, and it does not start (`check`)
The record says where each came from, to tell a person what changed since; `check` compares only what still lies where it was: data."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

CODE = (".py", ".pyi", ".pyc", ".pyx", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".rb", ".pl", ".pm",
        ".lua", ".php", ".jar", ".class", ".wasm", ".so", ".node", ".dll", ".dylib")
SETTINGS = (".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf")  # code when the command names it
NAMED = ("package.json", "pyproject.toml", "setup.py", "setup.cfg", "go.mod", "deno.json", "bunfig.toml", "tsconfig.json")
INSTALLED = ("node_modules", "site-packages", "__pypackages__", ".venv", "venv")
# Never taken for instructions unless a program that runs texts as code names the file itself: these change while a tool is used, which is what they are for.
DATA = (".csv", ".tsv", ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal", ".sqlite-wal", ".sqlite-shm", ".parquet", ".arrow", ".feather", ".log", ".jsonl", ".ndjson", ".lock",
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".ico", ".bmp", ".tif", ".tiff", ".pdf", ".mp3", ".wav", ".flac", ".ogg", ".opus", ".mp4", ".mkv", ".webm", ".mov",
        ".zip", ".gz", ".xz", ".zst", ".bz2", ".tar", ".7z", ".ttf", ".otf", ".woff", ".woff2", ".xls", ".xlsx", ".docx", ".pptx", ".odt", ".ods", ".npy", ".npz", ".safetensors", ".gguf", ".md")
SKIPPED = (".git", ".hg", ".svn", "__pycache__")
MOST_FILES, MOST_BYTES, MOST_LOOKS = 4000, 256 << 20, 60_000


class TooMuch(Exception):
    pass


class Moving(Exception):
    """A file changed while it was copied."""


class OverBudget(Exception):
    """The copies being made would take more than was set aside for them (capctl.copies_in_use)."""


BUDGET: list = []  # [bytes] new copies may still take, while a build or a migration holds a reservation; empty: no bound


def _spend(n: int) -> None:
    if BUDGET:
        BUDGET[0] -= n
        if BUDGET[0] < 0:
            raise OverBudget(f"{n} more bytes")


def sha_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def installed(path: str, name: str) -> bool:
    return name in INSTALLED or os.path.exists(os.path.join(path, "pyvenv.cfg"))


def environment_of(path: str) -> str | None:
    """The folder of installed packages a path lies in: a virtual environment or node_modules (the outermost), if any."""
    found, parts = None, Path(path).parts
    for i in range(len(parts) - 1, 1, -1):
        d = os.path.join(*parts[:i])
        if installed(d, parts[i - 1]):
            found = d
    return found


def is_code(name: str, mode: int) -> bool:
    return name.endswith(CODE) or name in NAMED or bool(mode & stat.S_IXUSR)


def inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def look(base: str, top: str, also=()) -> dict:
    """{files: {rel: source}, links: {rel: target}, folders: [installed]} of the code under base. Raises TooMuch beyond the caps. A link that leads
    out of `top` is left out: it would bring in what is not the project's."""
    files, links, folders, seen, size = {}, {}, [], 0, 0

    def walk(d: str, rel: str) -> bool:
        nonlocal seen, size
        code, beside = False, {}
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return False
        for e in entries:
            seen += 1
            if seen > MOST_LOOKS:
                raise TooMuch
            at = f"{rel}{e.name}"
            if e.is_symlink():
                real = os.path.realpath(e.path)
                if not inside(real, top) or not os.path.exists(real):
                    continue
                if inside(real, base) and (os.path.isdir(real) or is_code(os.path.basename(real), os.stat(real).st_mode)):
                    beside[at] = os.path.relpath(real, d)  # stays a link, to the copy
                elif os.path.isfile(real) and is_code(os.path.basename(real), os.stat(real).st_mode):
                    files[at], code = real, True
                    size += os.path.getsize(real)
                elif os.path.isfile(real):
                    beside[at] = real
                continue
            if e.is_dir():
                if e.name in SKIPPED:
                    continue
                if installed(e.path, e.name):
                    folders.append(e.path)
                    beside[at] = e.path
                elif walk(e.path, at + "/"):
                    code = True
                else:
                    beside[at] = e.path
            elif e.is_file():
                info = e.stat()
                if is_code(e.name, info.st_mode) or e.path in also:
                    files[at], code = e.path, True
                    size += info.st_size
                else:
                    beside[at] = e.path
            if len(files) > MOST_FILES or size > MOST_BYTES:
                raise TooMuch
        if code or not rel:
            links.update(beside)
            if len(links) > 4 * MOST_FILES:
                raise TooMuch
        return code
    walk(base, "")
    return {"files": files, "links": links, "folders": folders}


def widest(first: str, top: str, also=()) -> tuple[str, dict]:
    """The highest folder from `top` down to `first` whose code can be copied as a whole, with what is in it."""
    chain = [top]
    for part in Path(os.path.relpath(first, top)).parts if first != top else ():
        chain.append(os.path.join(chain[-1], part))
    for base in chain:
        try:
            return base, look(base, top, also)
        except TooMuch:
            continue
    raise TooMuch


def copy(source: str, to: Path) -> str:
    """One file into the version, by a descriptor that follows no link; its hash is that of what was written and read back (boundary.copy_fd)."""
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        to.parent.mkdir(parents=True, exist_ok=True)
        out = os.open(to, os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            got = _copier().copy_fd(fd, out)
        finally:
            os.close(out)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        to.unlink(missing_ok=True)
        raise Moving(source)
    to.chmod(0o755 if before.st_mode & stat.S_IXUSR else 0o644)
    return got


def folder_print(folder: str, only: str = "") -> dict:
    """What a folder is: `stat` is quick to check at every start and call, `content` settles it when only times moved. `only` "code": its code, for a
    folder of somebody's sources (an editable install); "text": all but plain data, beside a program that runs texts as code."""
    deep = hashlib.sha256()
    for rel, path, info in _listed(folder, only):
        deep.update(f"{rel}\0{_bytes_of(path, info)}\n".encode())
    return {"stat": folder_stat(folder, only), "content": deep.hexdigest(), **({"only": only} if only else {})}


def folder_stat(folder: str, only: str = "") -> str:
    quick = hashlib.sha256()
    for rel, _, info in _listed(folder, only):
        quick.update(f"{rel}\0{info.st_size}\0{info.st_mtime_ns}\0{info.st_ctime_ns}\0{info.st_mode}\n".encode())
    return quick.hexdigest()


def _listed(folder: str, only: str = ""):
    if only == "whole":  # all of it, as a person named it to be read: hidden files, caches and empty folders too; nothing that is not a file
        for d, subs, names in os.walk(folder):
            subs.sort()
            for name in sorted([*names, *subs]):
                path = os.path.join(d, name)
                try:
                    info = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
                    yield os.path.relpath(path, folder), path, info
        return
    for d, subs, names in os.walk(folder):
        subs[:] = sorted(s for s in subs if s not in ("__pycache__", ".cache", ".vite", ".git"))  # python is told to keep its caches elsewhere
        for name in sorted([*names, *(s for s in subs if os.path.islink(os.path.join(d, s)))]):
            path = os.path.join(d, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if not only or is_code(name, info.st_mode) or only == "text" and not name.lower().endswith(DATA):
                yield os.path.relpath(path, folder), path, info


def _bytes_of(path: str, info) -> str:
    try:
        return os.readlink(path) if stat.S_ISLNK(info.st_mode) else sha_file(path) if stat.S_ISREG(info.st_mode) else "-"
    except OSError:
        return "unreadable"


def file_stat(path: str) -> str:
    info = os.stat(path)
    return f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_ino}"


def leads_out(folder: str, exists=os.path.isdir) -> set[str]:
    """Folders of sources an installed folder only points at: a workspace's package behind a link, a python package installed in place. `exists`
    says which of the places named count (a build: also those outside its boundary, which it asks about by their names)."""
    out = set()
    for d in [folder, *(e.path for e in os.scandir(folder) if e.name.startswith("@") and e.is_dir())]:
        out |= {os.path.realpath(e.path) for e in os.scandir(d) if e.is_symlink() and exists(os.path.realpath(e.path))}
    for d, subs, names in os.walk(folder):
        subs[:] = [s for s in subs if s != "__pycache__"] if d.count(os.sep) - folder.count(os.sep) < 4 else []
        for name in names:
            if name.endswith(".pth") or name.startswith("__editable__"):
                with open(os.path.join(d, name), encoding="utf-8", errors="replace") as f:
                    out |= {os.path.realpath(x) for x in re.findall(r"""/[^'"\n:]+""", f.read()) if exists(x.rstrip())}
    return {x for x in out if not inside(x, folder)}


def has_code(folder: str) -> str | None:
    """A file of code in a folder that had none."""
    n = 0
    for d, subs, names in os.walk(folder):
        subs[:] = [s for s in subs if s not in SKIPPED]
        for name in names:
            n += 1
            path = os.path.join(d, name)
            try:
                if is_code(name, os.lstat(path).st_mode):
                    return path
            except OSError:
                continue
            if n > MOST_LOOKS:
                return None
    return None


def only(was: dict) -> str:
    """Which of a folder's files count. A kernel up to 0.2.2 wrote `code: true` for what is "code" now."""
    return was.get("only") or ("code" if was.get("code") else "")


def _copier():
    """boundary, the one way a copy is made (copy_fd); imported when a copy is made: this file is also run by itself, by the host's check."""
    if __package__:
        from . import boundary
    else:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from capkit import boundary
    return boundary


def freeze_file(path: str, store: Path, sha256: str | None = None) -> str:
    """The file, kept by its content in the store: what the version runs. `sha256`: what it has to be, else it changed (Moving)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(f.fileno())
        exe = bool(before.st_mode & stat.S_IXUSR)
        # one only its owner may read (a key) stays so: a copy never lets more people read it than the file did (2026-12-14, sixth review)
        private = not before.st_mode & (stat.S_IRGRP | stat.S_IROTH)
        blobs = store / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)
        tmp = blobs / f".{os.getpid()}.{os.urandom(4).hex()}"
        spent = [0]

        def spend(n):
            _spend(n)  # before it is written: the store never holds more than was set aside, a file that grows meanwhile too
            spent[0] += n
        out = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            # written whole, on disk and read back, or not kept: the blob's name is the hash of what it holds (review 40b, finding 4)
            got = _copier().copy_fd(f.fileno(), out, spend)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            os.close(out)
        after = os.fstat(f.fileno())
    spent = spent[0]
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size) or sha256 and got != sha256:
        tmp.unlink()
        if BUDGET:
            BUDGET[0] += spent
        raise Moving(path)
    blob = blobs / (got + ("-x" if exe else "") + ("-p" if private else ""))
    if blob.exists():
        tmp.unlink()
        os.utime(blob)
        if BUDGET:
            BUDGET[0] += spent  # it was there already
    else:
        tmp.chmod((0o555 if exe else 0o444) & (0o500 if private else 0o777))
        os.replace(tmp, blob)
    return str(blob)


REWRITTEN = re.compile(r"(^pyvenv\.cfg|\.pth|^__editable__.*\.py|\.egg-link)$")  # where an installed folder names other folders by their path


def freeze_tree(folder: str, was: dict, store: Path, moved: dict | None = None) -> str:
    """The folder as it was recorded (folder_print), as a tree in the store. Of a folder kept for its code only, the rest stays where it is, behind links.
    `moved`: {folder: its copy} of what was kept before it; where it names one of those by its path (a virtual environment its interpreter, an editable
    install its sources) it names the copy."""
    want, kind, moved = was["content"], only(was), moved or {}
    out = store / "trees" / hashlib.sha256(f"{folder}\0{kind}\0{want}\0{json.dumps(moved, sort_keys=True)}".encode()).hexdigest()[:40]
    if out.is_dir():
        os.utime(out)  # in use again: what is cleared away is what nothing has used for a while (capctl.store_gc)
        return str(out)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.{os.urandom(4).hex()}")
    tmp.mkdir(parents=True)
    deep, kept = hashlib.sha256(), set()
    for rel, path, info in _listed(folder, kind):
        to = tmp / rel
        to.parent.mkdir(parents=True, exist_ok=True)
        if stat.S_ISLNK(info.st_mode):
            said = os.readlink(path)
            os.symlink(said, to)
        elif stat.S_ISDIR(info.st_mode):
            to.mkdir(exist_ok=True)
            said = "-"
        elif stat.S_ISREG(info.st_mode):
            blob = freeze_file(path, store)
            said = Path(blob).name.split("-")[0]
            if moved and REWRITTEN.search(os.path.basename(path)):
                text = Path(blob).read_text(encoding="utf-8", errors="surrogateescape")
                for live in sorted(moved, key=len, reverse=True):
                    text = re.sub(re.escape(live) + r"(?=[/'\"\s:]|$)", moved[live].replace("\\", "\\\\"), text, flags=re.M)
                blob = _blob(text.encode(errors="surrogateescape"), info.st_mode & stat.S_IXUSR, store)
            os.link(blob, to)
        else:
            said = "-"
        kept.add(rel)
        deep.update(f"{rel}\0{said}\n".encode())
    if deep.hexdigest() != want:
        _drop(tmp)
        raise Moving(folder)
    if kind and kind != "whole":
        for d, subs, names in os.walk(folder):
            subs[:] = [s for s in subs if s not in ("__pycache__", ".cache", ".vite", ".git") and not os.path.islink(os.path.join(d, s))]
            for s in subs:
                (tmp / os.path.relpath(os.path.join(d, s), folder)).mkdir(parents=True, exist_ok=True)
            for name in names:
                rel = os.path.relpath(os.path.join(d, name), folder)
                to = tmp / rel
                if rel not in kept and not os.path.lexists(to):
                    to.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(os.path.join(d, name), to)  # data stays where it is
    for d, subs, _ in os.walk(tmp, topdown=False):
        for s in subs:
            if not os.path.islink(os.path.join(d, s)):
                os.chmod(os.path.join(d, s), 0o555)
    os.chmod(tmp, 0o555)
    try:
        os.replace(tmp, out)
    except OSError:  # made meanwhile by another build
        _drop(tmp)
    return str(out)


def _blob(data: bytes, exe, store: Path) -> str:
    blob = store / "blobs" / (hashlib.sha256(data).hexdigest() + ("-x" if exe else ""))
    if not blob.exists():
        _spend(len(data))
        tmp = blob.with_name(f".{os.getpid()}.{os.urandom(4).hex()}")
        tmp.write_bytes(data)
        tmp.chmod(0o555 if exe else 0o444)
        os.replace(tmp, blob)
    else:
        os.utime(blob)
    return str(blob)


def _drop(d: Path) -> None:
    for x, subs, _ in os.walk(d):
        for s in subs:
            if not os.path.islink(os.path.join(x, s)):
                os.chmod(os.path.join(x, s), 0o755)
    os.chmod(d, 0o755)
    import shutil
    shutil.rmtree(d)


def record_of(files: dict, folders: dict, data=()) -> dict:
    """What is written into the version: the files with their stat too, so that a check reads only what moved."""
    out = {}
    for path, sha in files.items():
        try:
            out[path] = {"sha256": sha, "stat": file_stat(path)}
        except OSError:
            out[path] = {"sha256": sha, "stat": ""}
    return {"files": out, "folders": folders, "data": list(data), "frozen": True}


def check(record: dict, known: dict | None = None) -> tuple[list[str], dict]:
    """(what of a version's dependencies outside it is not what it was tested with, {path: stat} of what only looks different now and was read through
    to find that out; handed back as `known` it need not be read again)."""
    out, same, known = [], {}, known or {}
    if record.get("frozen"):  # it runs its own copies
        return [found for folder in record.get("data") or [] if (found := has_code(folder))], {}
    for path, was in (record.get("files") or {}).items():
        was = was if isinstance(was, dict) else {"sha256": was, "stat": ""}
        try:
            now = file_stat(path)
            if now in (was["stat"], known.get(path)):
                continue
            if sha_file(path) == was["sha256"]:
                same[path] = now
                continue
        except OSError:
            pass
        out.append(path)
    out += [found for folder in record.get("data") or [] if (found := has_code(folder))]
    for folder, was in (record.get("folders") or {}).items():
        if os.path.isdir(folder):
            now = folder_stat(folder, only(was))
            if now in (was["stat"], known.get(folder)):
                continue
            if folder_print(folder, only(was))["content"] == was["content"]:
                same[folder] = now
                continue
        out.append(folder)
    return out, same


def read(path) -> dict:
    return json.loads(Path(path).read_text())


if __name__ == "__main__":
    moved, same = check(read(sys.argv[1]), json.loads(sys.argv[2]) if len(sys.argv) > 2 else None)
    print(json.dumps({"moved": moved, "same": same}))
