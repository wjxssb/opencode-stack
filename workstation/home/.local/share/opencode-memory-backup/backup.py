#!/usr/bin/env python3
"""Online backup of Memory v2.5 (~/.local/share/opencode-memory): memory.db through SQLite's backup API (consistent while the
plugin writes), the tombstone key and the profile cards; then integrity_check of the copy. A run is written to <stamp>.partial
and renamed only after the check passes; the newest --keep good copies are kept, older ones removed only after a good run.
Installed 2026-12-05 (memory audit): engmem's backup timer was the only one and was retired with engmem on 2026-12-04, so the
live memory had none. Rollback: systemctl --user disable --now opencode-memory-backup.timer (copies stay)."""
import argparse, json, shutil, sqlite3, sys, time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--src", default=str(Path.home() / ".local/share/opencode-memory"))
ap.add_argument("--dest", required=True)
ap.add_argument("--keep", type=int, default=14)
a = ap.parse_args()
src, dest = Path(a.src), Path(a.dest)
dest.mkdir(parents=True, exist_ok=True, mode=0o700)
stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
work = dest / f"{stamp}.partial"
work.mkdir(mode=0o700)
began = time.monotonic()
s = sqlite3.connect(f"file:{src / 'memory.db'}?mode=ro", uri=True, timeout=60)
d = sqlite3.connect(work / "memory.db")
s.backup(d, pages=4096, sleep=0.01)
s.close()
check = d.execute("PRAGMA integrity_check").fetchone()[0]
facts = d.execute("SELECT count(*) FROM facts").fetchone()[0]
d.close()
if check != "ok":
    work.rename(dest / f"{stamp}.failed")
    print(json.dumps({"ok": False, "integrity": check}))
    sys.exit(1)
for name in ("memory.db.tombstone-key",):
    if (src / name).exists():
        shutil.copy2(src / name, work / name)
if (src / "profile").is_dir():
    shutil.copytree(src / "profile", work / "profile")
(work / "MANIFEST.json").write_text(json.dumps({"stamp": stamp, "facts": facts, "integrity": check,
                                               "bytes": (work / "memory.db").stat().st_size}))
work.rename(dest / stamp)
good = sorted(p for p in dest.iterdir() if p.is_dir() and p.name[:8].isdigit() and "." not in p.name)
for old in good[:-a.keep]:
    shutil.rmtree(old)
print(json.dumps({"ok": True, "stamp": stamp, "facts": facts, "s": round(time.monotonic() - began, 1), "kept": min(len(good), a.keep)}))
