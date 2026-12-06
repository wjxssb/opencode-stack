#!/usr/bin/env python3
"""The host side of an OpenCode remote capability pack: what runs on the machine you SSH into.

  python3 host.py install  --root R --tarball T     verify every file's sha256, install under R/packs/<id>, switch
                                                     R/packs/current to it at once (the previous one is kept)
  python3 host.py doctor   --root R [--home H]      which capabilities this host can run now, and why not the others;
                                                     prints the runtimeConfig (OpenCode config) for the ready ones
  python3 host.py rollback --root R                  switch R/packs/current back to the previous pack
  python3 host.py status   --root R                  current and previous packs

Only the standard library; Python 3.8+. Writes nothing outside R. Every command prints one JSON object; exit 0 = ok.
Secrets and runtime state (sockets, bearer files) never travel in a pack: the doctor looks for the host's own.
"""
import argparse
import hashlib
import json
import os
import shutil
import socket
import stat
import sys
import tarfile
import tempfile
import time
from pathlib import Path


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path, value):
    tmp = Path(f"{path}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def packs(root):
    return Path(root).expanduser() / "packs"


def current(root):
    link = packs(root) / "current"
    return Path(os.readlink(link)).name if link.is_symlink() else None


def switch(root, pack_id):
    """Point packs/current at pack_id in one rename; the replaced target is remembered as previous."""
    base = packs(root)
    before = current(root)
    tmp = base / f".current.{os.getpid()}"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(pack_id, tmp)
    os.replace(tmp, base / "current")
    history = base / "history.json"
    rows = json.loads(history.read_text()) if history.exists() else []
    rows.append({"at": time.time(), "current": pack_id, "previous": before})
    write_json(history, rows[-50:])
    return before


def install(root, tarball):
    base = packs(root)
    base.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball) as tf:
        names = tf.getnames()
        top = {n.split("/", 1)[0] for n in names}
        if len(top) != 1:
            raise Refused("PACK_LAYOUT", f"a pack has one top directory, this one has {sorted(top)[:5]}")
        pack_id = top.pop()
        if not pack_id.startswith("pack-"):
            raise Refused("PACK_LAYOUT", f"unexpected top directory {pack_id!r}")
        final = base / pack_id
        if final.exists():
            verify(final)
            before = switch(root, pack_id)
            return {"ok": True, "pack": pack_id, "existing": True, "previous": before}
        work = Path(tempfile.mkdtemp(prefix=".incoming-", dir=base))
        try:
            tf.extractall(work, filter="data") if sys.version_info >= (3, 12) else safe_extract(tf, work)
            verify(work / pack_id)
            for p in sorted((work / pack_id).rglob("*"), reverse=True):
                if p.is_file() and not p.is_symlink():
                    p.chmod(0o555 if os.access(p, os.X_OK) else 0o444)
            os.replace(work / pack_id, final)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    before = switch(root, pack_id)
    return {"ok": True, "pack": pack_id, "previous": before}


def safe_extract(tf, dest):
    dest = Path(dest).resolve()
    for m in tf.getmembers():
        target = (dest / m.name).resolve()
        if not str(target).startswith(str(dest) + os.sep) or m.issym() or m.islnk() or m.isdev():
            raise Refused("PACK_LAYOUT", f"refused member {m.name!r}")
    tf.extractall(dest)


def verify(pack_dir):
    manifest = json.loads((Path(pack_dir) / "MANIFEST.json").read_text())
    bad = []
    for rel, want in manifest["files"].items():
        p = Path(pack_dir) / rel
        if not p.is_file() or sha(p) != want:
            bad.append(rel)
    if bad:
        raise Refused("PACK_DAMAGED", f"{len(bad)} file(s) do not match the manifest: {bad[:5]}")
    return manifest


def resolve(value, pack_dir, home):
    if isinstance(value, str):
        return value.replace("${PACK}", str(pack_dir)).replace("${HOME}", str(home))
    if isinstance(value, list):
        return [resolve(v, pack_dir, home) for v in value]
    if isinstance(value, dict):
        return {k: resolve(v, pack_dir, home) for k, v in value.items()}
    return value


def socket_answers(path, timeout=1.0):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(str(path))
        s.close()
        return True
    except OSError:
        return False


def doctor(root, home=None):
    home = Path(home or os.path.expanduser("~"))
    pack_id = current(root)
    if not pack_id:
        raise Refused("NO_PACK", f"nothing installed under {packs(root)}; install a pack first")
    pack_dir = packs(root) / "current"
    manifest = verify(packs(root) / pack_id)
    ready, unavailable = [], []
    for item in manifest["items"]:
        reasons = []
        for need in item.get("needs", []):
            path = Path(resolve(need["path"], pack_dir, home))
            kind = need["kind"]
            if kind == "file" and not path.is_file():
                reasons.append(f"{need.get('what', 'a file')} is missing: {path}")
            elif kind == "executable" and not (path.is_file() and os.access(path, os.X_OK)):
                reasons.append(f"{need.get('what', 'a program')} is missing or not executable: {path}")
            elif kind == "socket" and not (path.exists() and stat.S_ISSOCK(path.stat().st_mode) and socket_answers(path)):
                reasons.append(f"{need.get('what', 'a service')} does not answer on {path}")
            elif kind == "secret" and not path.is_file():
                reasons.append(f"{need.get('what', 'a credential')} is missing: {path} (secrets never travel in a pack)")
        for program in item.get("programs", []):
            if not shutil.which(program):
                reasons.append(f"{program} is not installed on this host")
        entry = {"name": item["name"], "kind": item["kind"]}
        if reasons:
            unavailable.append({**entry, "reasons": reasons, "fix": item.get("fix")})
        else:
            ready.append(entry)
    names = {r["name"] for r in ready}
    config = {"plugins": [resolve(item["config"], pack_dir, home) for item in manifest["items"]
                          if item["kind"] == "plugin" and item["name"] in names]}
    mcp = {item["name"]: resolve(item["config"], pack_dir, home) for item in manifest["items"]
           if item["kind"] == "mcp" and item["name"] in names}
    if mcp:
        config["mcp"] = mcp
    return {"ok": True, "pack": pack_id, "home": str(home), "ready": ready, "unavailable": unavailable,
            "runtimeConfig": config}


def rollback(root):
    history = packs(root) / "history.json"
    rows = json.loads(history.read_text()) if history.exists() else []
    now = current(root)
    previous = next((r["previous"] for r in reversed(rows) if r["current"] == now and r.get("previous")), None)
    if not previous or not (packs(root) / previous).is_dir():
        raise Refused("NO_PREVIOUS", "no earlier pack to go back to")
    verify(packs(root) / previous)
    switch(root, previous)
    return {"ok": True, "pack": previous, "was": now}


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("install"); s.add_argument("--root", required=True); s.add_argument("--tarball", required=True)
    s = sub.add_parser("doctor"); s.add_argument("--root", required=True); s.add_argument("--home")
    s = sub.add_parser("rollback"); s.add_argument("--root", required=True)
    s = sub.add_parser("status"); s.add_argument("--root", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "install":
            out = install(a.root, a.tarball)
        elif a.cmd == "doctor":
            out = doctor(a.root, a.home)
        elif a.cmd == "rollback":
            out = rollback(a.root)
        else:
            history = packs(a.root) / "history.json"
            out = {"ok": True, "current": current(a.root),
                   "history": json.loads(history.read_text())[-5:] if history.exists() else []}
    except Refused as error:
        print(json.dumps({"ok": False, "code": error.code, "message": str(error)}))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
