"""Build an immutable engineering-memory release and (optionally) activate it.

  python3 production/tools/release.py build            # copy engmem/ + plugin/ into releases/<version>, write manifest
  python3 production/tools/release.py activate <ver>   # atomic switch of ~/.local/share/engineering-memory/current
  python3 production/tools/release.py verify [<ver>]   # re-hash a release against its manifest

The release directory is made read-only after build. `current` is the only
mutable pointer; the previous target is recorded for rollback.
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOT = Path.home() / ".local/share/engineering-memory"
REL = ROOT / "releases"


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def entries(d):
    """Inspect without following a link or opening a special file."""
    root = Path(d)
    result = {".": root.lstat()}
    pending = [root] if stat.S_ISDIR(result["."].st_mode) else []
    while pending:
        directory = pending.pop()
        for p in sorted(directory.iterdir()):
            observed = p.lstat()
            result[str(p.relative_to(root))] = observed
            if stat.S_ISDIR(observed.st_mode):
                pending.append(p)
    return result


def manifest(d):
    files = {}
    for name, observed in sorted(entries(d).items()):
        if not (stat.S_ISREG(observed.st_mode) or stat.S_ISDIR(observed.st_mode)):
            raise ValueError("release_requires_ordinary_files_and_directories")
        if stat.S_ISREG(observed.st_mode) and name != "MANIFEST.json":
            files[name] = sha(Path(d) / name)
    return files


def valid_relative(name):
    return (isinstance(name, str) and name not in ("", ".")
            and not Path(name).is_absolute() and ".." not in Path(name).parts
            and Path(name).as_posix() == name)


def build():
    commit = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(["git", "-C", str(REPO), "status", "--porcelain"], text=True).strip()
    if dirty:
        sys.exit("refusing to build from an uncommitted workspace:\n" + dirty)
    version = json.loads((REPO / "engmem/VERSION.json").read_text())["version"] + "-" + commit[:10]
    inputs=None;executable=set()
    if version.startswith('1.0.0-rc7-'):
        source=REPO/'production/release-inputs.json'
        if not source.is_file():sys.exit('rc7 requires qualified complete release inputs')
        inputs=json.loads(source.read_text())
        required={'owner','engmem','adapter','configs','services','privacy','schema','tokenizer','hindsight','pg','extractor','tencent_registry','code_provider'}
        if (inputs.get('schema')!='engineering-memory-release-inputs/1'
                or inputs.get('source_gates_pass') is not True
                or set(inputs.get('qualified_components',[]))!=required):
            sys.exit('rc7 component qualification incomplete')
        for evidence in inputs['qualification_receipts']:
            p=REPO/evidence['path']
            if sha(p)!=evidence['sha256']:sys.exit('qualification receipt changed')
    dest = REL / version
    if dest.exists():
        sys.exit(f"release {version} already exists (immutable)")
    tmp = REL / (version + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    shutil.copytree(REPO / "engmem", tmp / "engmem", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / "plugin", tmp / "plugin", ignore=shutil.ignore_patterns("node_modules", "test"))
    shutil.copytree(REPO/'tests',tmp/'tests',ignore=shutil.ignore_patterns('__pycache__'))
    if inputs:
        (tmp/'RELEASE_INPUTS.json').write_text(json.dumps(inputs,indent=2)+'\n')
        for item in inputs['packages']:
            relative=Path(item['target']);source=Path(item['source'])
            if (relative.is_absolute() or '..' in relative.parts or source.is_symlink()
                    or not source.is_file() or sha(source)!=item['sha256']):
                sys.exit('unqualified package identity or path')
            target=tmp/relative
            if target.exists():sys.exit('duplicate package target')
            target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,target)
            if sha(target)!=item['sha256']:sys.exit('package changed during copy')
            if item.get('executable'):executable.add(str(relative))
    files = manifest(tmp)
    directories = sorted(name for name, observed in entries(tmp).items()
                         if name != "." and stat.S_ISDIR(observed.st_mode))
    (tmp / "MANIFEST.json").write_text(json.dumps({"version": version, "source_commit": commit,
                                                   "built_at": datetime.now(timezone.utc).isoformat(),
                                                   "files": files, "directories": directories,
                                                   'executables':sorted(executable),
                                                   'release_inputs_sha256':sha(REPO/'production/release-inputs.json') if inputs else None}, indent=1))
    os.rename(tmp, dest)
    for p in dest.rglob("*"):
        os.chmod(p, 0o555 if p.is_dir() or str(p.relative_to(dest)) in executable else 0o444)
    os.chmod(dest, 0o555)
    print(json.dumps({"built": version, "files": len(files), "manifest_sha256": sha(dest / "MANIFEST.json")}))


def verify(version=None):
    try:
        if version is not None and (not valid_relative(version) or len(Path(version).parts) != 1):
            raise ValueError("invalid_release_version")
        d = (ROOT / "current").resolve(strict=True) if version is None else REL / version
        if d.parent.resolve() != REL.resolve() or d.is_symlink():
            raise ValueError("release_target_not_an_ordinary_release")
        observed = entries(d)
        manifest_entry = observed.get("MANIFEST.json")
        if not manifest_entry or not stat.S_ISREG(manifest_entry.st_mode):
            raise ValueError("ordinary_manifest_required")
        m = json.loads((d / "MANIFEST.json").read_text())
        files, executable = m["files"], m.get("executables", [])
        if not isinstance(files, dict) or not isinstance(executable, list):
            raise ValueError("invalid_manifest_structure")
        declared_directories = m.get("directories")
        if declared_directories is None:
            # Earlier immutable releases did not inventory empty directories.
            declared_directories = sorted({str(parent) for name in files
                for parent in Path(name).parents if str(parent) != "."})
        if not isinstance(declared_directories, list):
            raise ValueError("invalid_directory_inventory")
        invalid = sorted(str(k) for k in [*files, *executable, *declared_directories]
                         if not valid_relative(k))
        if "MANIFEST.json" in files:
            invalid.append("MANIFEST.json")
        invalid_executables = sorted(str(name) for name in executable if name not in files)
        if len(set(executable)) != len(executable):
            invalid_executables.append("duplicate_entry")
        if len(set(declared_directories)) != len(declared_directories):
            invalid.append("duplicate_directory_entry")
        links = sorted(name for name, value in observed.items() if stat.S_ISLNK(value.st_mode))
        special = sorted(name for name, value in observed.items()
                         if not (stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode)
                                 or stat.S_ISLNK(value.st_mode)))
        modes = []
        for name, value in observed.items():
            if not (stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode)):
                continue
            expected = 0o555 if stat.S_ISDIR(value.st_mode) or name in executable else 0o444
            if stat.S_IMODE(value.st_mode) != expected:
                modes.append({"path": name, "expected": oct(expected),
                              "observed": oct(stat.S_IMODE(value.st_mode))})
        actual = {name: sha(d/name) for name, value in observed.items()
                  if name != "MANIFEST.json" and stat.S_ISREG(value.st_mode)}
        bad = sorted(k for k, v in files.items() if actual.get(k) != v)
        extra = sorted(set(actual) - set(files))
        actual_directories = {name for name, value in observed.items()
                              if name != "." and stat.S_ISDIR(value.st_mode)}
        missing_directories = sorted(set(declared_directories) - actual_directories)
        extra_directories = sorted(actual_directories - set(declared_directories))
        report = {"version": m["version"], "files": len(files), "mismatched": bad,
                  "unexpected": extra, "invalid_paths": invalid, "symlinks": links,
                  "special_files": special, "invalid_modes": modes,
                  "invalid_executables": invalid_executables,
                  "missing_directories": missing_directories,
                  "unexpected_directories": extra_directories}
        print(json.dumps(report))
        return not (bad or extra or invalid or links or special or modes or
                    invalid_executables or missing_directories or extra_directories)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "FAIL_RELEASE_VERIFY", "error_type": type(exc).__name__}))
        return False


def activate(version):
    target = REL / version
    if not target.is_dir() or not verify(version):
        sys.exit("release missing or failed verification")
    cur = ROOT / "current"
    previous = os.readlink(cur) if cur.is_symlink() else None
    tmp = ROOT / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(f"releases/{version}", tmp)
    os.replace(tmp, cur)
    log = ROOT / "activations.jsonl"
    with log.open("a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "activated": version, "previous": previous}) + "\n")
    print(json.dumps({"activated": version, "previous": previous}))


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "build":
        build()
    elif cmd == "activate":
        activate(sys.argv[2])
    elif cmd == "verify":
        sys.exit(0 if verify(sys.argv[2] if len(sys.argv) > 2 else None) else 1)
