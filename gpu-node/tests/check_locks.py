#!/usr/bin/env python3
"""Check that every pin in requirements/*/requirements.lock can be installed on the target platform.

For each `name==version` the package index is asked (PyPI JSON API; the PyTorch cu126 index for `+cu126` builds) whether
a wheel exists for CPython 3.13 on manylinux x86_64 (or a pure-Python wheel). A pin with only a source archive is reported
as SDIST (pip would build it). Needs network access; downloads metadata only.

    python3 tests/check_locks.py [--python 313]
"""
import argparse, json, re, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TORCH_INDEX = "https://download.pytorch.org/whl/cu126/{name}/"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "lock-check/1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def compatible(filename, py):
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    pyt, abi, plat = parts[-3], parts[-2], parts[-1]
    py_ok = any(t in (f"cp{py}", "py3", "py2.py3") or (t.startswith("cp3") and abi == "abi3" and int(t[3:] or 0) <= int(py[1:]))
                for t in pyt.split("."))
    plat_ok = any(p == "any" or (("manylinux" in p or p.startswith("linux")) and p.endswith("x86_64")) for p in plat.split("."))
    return py_ok and plat_ok


def check(name, version, py):
    if "+" in version:
        html = fetch(TORCH_INDEX.format(name=name.lower()))
        files = [f.replace("%2B", "+") for f in re.findall(r'>([^<]+\.whl)<', html)]
        files = [f for f in files if f.split("-")[1] == version]
        return "WHEEL" if any(compatible(f, py) for f in files) else "MISSING"
    try:
        data = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
    except Exception:
        return "MISSING"
    urls = data.get("urls", [])
    if any(compatible(u["filename"], py) for u in urls):
        return "WHEEL"
    return "SDIST" if any(u["packagetype"] == "sdist" for u in urls) else "MISSING"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default="313")
    a = ap.parse_args()
    bad = 0
    for lock in sorted(ROOT.glob("requirements/*/requirements.lock")):
        pins = [l.split("==") for l in lock.read_text().splitlines() if "==" in l and not l.startswith("#")]
        result = {}
        for name, version in pins:
            result.setdefault(check(name, version, a.python), []).append(f"{name}=={version}")
        status = {k: len(v) for k, v in result.items()}
        print(f"{lock.relative_to(ROOT)}: {len(pins)} pins {status}")
        for k in ("SDIST", "MISSING"):
            for p in result.get(k, []):
                print(f"    {k}: {p}")
        bad += len(result.get("MISSING", []))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
