"""Working files the gateway makes (Live clips) are kept for a while and within a size, never forever: originals and
answers are elsewhere and are not touched here."""
import os
import shutil
import time


def retain(root, keep_s, max_bytes, busy=(), fresh_s=3600.0, work_s=None, now=None):
    """Delete files under `root` older than keep_s, then the oldest while together they are over max_bytes. Files younger
    than fresh_s and files in `busy` stay. With work_s, a folder directly under root untouched that long is an abandoned
    working folder and goes whole (its files are not looked at before). Returns what was deleted and what is left."""
    now = now or time.time()
    busy = {os.path.realpath(p) for p in busy}
    files, gone = [], 0
    for at, dirs, names in os.walk(root):
        if work_s is not None and at == root:
            for d in dirs:
                p = os.path.join(at, d)
                try:
                    if now - os.stat(p).st_mtime > work_s:
                        shutil.rmtree(p, ignore_errors=True)
                        gone += 1
                except OSError:
                    pass
            dirs[:] = []
        for n in names:
            p = os.path.join(at, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, p))
    total = sum(f[1] for f in files)
    for mtime, size, p in sorted(files):
        age = now - mtime
        if age <= fresh_s or (age <= keep_s and total <= max_bytes) or os.path.realpath(p) in busy:
            continue
        try:
            os.unlink(p)
            total -= size
            gone += 1
        except OSError:
            pass
    return {"deleted": gone, "bytes": total}
