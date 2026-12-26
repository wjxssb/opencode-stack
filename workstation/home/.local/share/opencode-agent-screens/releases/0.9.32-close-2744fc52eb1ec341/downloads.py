"""Watches the browser's downloads folder for files started or finished while the side panel has a web page open.

2026-12-24 (II.2): clicking Download / Export / slow Blob generation in a sidebar web page saved quietly into ~/Downloads,
leaving neither the user nor the agent knowing whether it saved or where. Chrome writes `<name>.crdownload` while saving
and renames it to `<name>` when finished; tracking both handles slow multi-second downloads reliably.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

KEEP_S = 600.0
MAX_RECENT = 20
IGNORE_SUFFIXES = (".crdownload", ".part", ".tmp", ".download")


def default_dir() -> Path:
    custom = os.environ.get("OPENCODE_DOWNLOADS_DIR")
    if custom:
        return Path(os.path.realpath(os.path.expanduser(custom)))
    return Path(os.path.realpath(os.path.expanduser("~/Downloads")))


class Tracker:
    def __init__(self, folder: Path | None = None):
        self.folder = Path(os.path.realpath(folder)) if folder is not None else default_dir()
        self.seeded = False
        self.baseline: dict[str, tuple[int, int]] = {}
        self.partials: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.last_scan = 0.0

    def _scan_dir(self) -> dict[str, tuple[int, int, bool]]:
        out: dict[str, tuple[int, int, bool]] = {}
        try:
            with os.scandir(self.folder) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                    except OSError:
                        continue
                    out[name] = (st.st_size, st.st_mtime_ns, name.endswith(".crdownload"))
        except OSError:
            pass
        return out

    def seed(self) -> None:
        self.baseline = {name: (sz, mt) for name, (sz, mt, partial) in self._scan_dir().items() if not partial}
        self.seeded = True

    def poll(self, has_web: bool, now: float | None = None, mono: float | None = None) -> bool:
        now = time.time() if now is None else now
        mono = time.monotonic() if mono is None else mono
        if not has_web and not self.partials:
            return False
        interval = 0.35 if (has_web or self.partials) else 2.0
        if mono - self.last_scan < interval:
            return False
        self.last_scan = mono
        if not self.seeded:
            self.seed()
            return False

        before = self.snapshot()
        entries = self._scan_dir()
        seen_partials = set()
        for name, (size, mtime_ns, is_partial) in entries.items():
            if is_partial:
                target = name[: -len(".crdownload")]
                if not target:
                    continue
                seen_partials.add(target)
                rec = self.partials.get(target)
                if rec is None:
                    ident = f"dl_{target}_{mtime_ns}"
                    rec = {"id": ident, "name": target, "path": str(self.folder / target), "bytes": size,
                           "state": "downloading", "at": now}
                    self.partials[target] = rec
                    self.items[ident] = rec
                else:
                    rec["bytes"] = size
                    rec["at"] = now
            else:
                if name.endswith(IGNORE_SUFFIXES):
                    continue
                old = self.baseline.get(name)
                if target_rec := self.partials.pop(name, None):
                    target_rec.update({"bytes": size, "state": "done", "at": now})
                    self.baseline[name] = (size, mtime_ns)
                elif old is None or old != (size, mtime_ns):
                    ident = f"dl_{name}_{mtime_ns}"
                    self.items[ident] = {"id": ident, "name": name, "path": str(self.folder / name),
                                         "bytes": size, "state": "done", "at": now}
                    self.baseline[name] = (size, mtime_ns)

        # Any .crdownload that vanished: check if target exists cleanly, otherwise mark interrupted or drop
        for target in [t for t in self.partials if t not in seen_partials]:
            if target in entries and not entries[target][2]:
                sz, mt, _ = entries[target]
                rec = self.partials.pop(target)
                rec.update({"bytes": sz, "state": "done", "at": now})
                self.baseline[target] = (sz, mt)
            elif now - self.partials[target]["at"] > 5.0:
                gone = self.partials.pop(target)
                self.items.pop(gone["id"], None)

        # Trim stale done entries older than KEEP_S
        cutoff = now - KEEP_S
        stale = [k for k, v in self.items.items() if v["state"] == "done" and v["at"] < cutoff]
        for k in stale:
            self.items.pop(k, None)
        if len(self.items) > MAX_RECENT:
            oldest = sorted(self.items, key=lambda k: self.items[k]["at"])[: len(self.items) - MAX_RECENT]
            for k in oldest:
                if self.items[k]["state"] == "done":
                    self.items.pop(k, None)

        return self.snapshot() != before

    def snapshot(self) -> list[dict]:
        return [dict(v) for v in sorted(self.items.values(), key=lambda x: x["at"])]
