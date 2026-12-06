#!/usr/bin/env python3
"""Apply a private, database-bound observer policy before the native process starts.

The policy is local configuration, never a copied provider credential. Isolated
databases keep their own environment. Explicit conflicting observer values fail
before any process starts rather than silently recording against another epoch.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

KEYS = frozenset({"OPENCODE_OWNER_EVIDENCE", "OPENCODE_OWNER_EVIDENCE_EPOCH",
                  "OPENCODE_OWNER_EVIDENCE_BINDINGS", "OPENCODE_OWNER_EVIDENCE_VALIDATORS"})


def select_code_manifest(environment):
    env = dict(environment)
    if env.get("OPENCODE_OWNER_CODE_MANIFEST") or not env.get("OPENCODE_RELEASE"):
        return env
    root = Path(env["OPENCODE_RELEASE"]).resolve(strict=True) / "code-helper"
    matches = []
    for name in ("manifest.local.json", "manifest.deb.json"):
        path = root / name
        if not path.exists():
            continue
        manifest = json.loads(read_owned(path))
        if manifest.get("schema") != "opencode-owner-code-helper/v1":
            raise ValueError("unknown code helper manifest")
        try:
            for key in ("python", "node"):
                tool = manifest[key]
                with open(tool["path"], "rb") as file:
                    if hashlib.file_digest(file, "sha256").hexdigest() != tool["sha256"]:
                        raise ValueError("host tool does not match")
            matches.append(path)
        except (OSError, ValueError, KeyError):
            continue
    if len(matches) != 1:
        raise ValueError("no unique qualified code helper host")
    # Native owner.code verifies the complete file and ELF dependency inventory
    # before each analysis. Selection never makes an unqualified host current.
    env["OPENCODE_OWNER_CODE_MANIFEST"] = str(matches[0])
    return env


def read_owned(path, private=False):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("observer input must be a canonical path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or
                before.st_mode & (0o077 if private else 0o022) or before.st_size > 32 << 20):
            raise ValueError("observer input ownership or mode is invalid")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read((32 << 20) + 1)
        after = os.fstat(fd)
        if (len(raw) > 32 << 20 or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise ValueError("observer input changed during read")
        return raw
    finally:
        os.close(fd)


def apply(environment):
    env = dict(environment)
    home = Path(env.get("HOME", str(Path.home())))
    config = Path(env.get("XDG_CONFIG_HOME", str(home / ".config"))) / "opencode"
    policy_path = config / "owner-environment.json"
    # A dangling or foreign policy is an error; only absence means no policy.
    if not policy_path.exists() and not policy_path.is_symlink():
        return env
    policy = json.loads(read_owned(policy_path, private=True))
    if policy.get("schema") != "opencode.owner-environment/v1":
        raise ValueError("unknown observer policy schema")
    database = Path(env.get("OPENCODE_DB", str(Path(env.get("XDG_DATA_HOME", str(home / ".local/share"))) / "opencode/opencode.db")))
    expected = Path(policy.get("database", ""))
    if not expected.is_absolute() or expected.resolve(strict=True) != expected:
        raise ValueError("observer policy database path is invalid")
    if database.resolve() != expected:
        if not database.exists() or not os.path.samefile(database, expected):
            return env
        raise ValueError("canonical database accessed through an alias")
    values = policy.get("environment", {})
    if set(values) != KEYS or values.get("OPENCODE_OWNER_EVIDENCE") != "1":
        raise ValueError("observer policy variables are invalid")
    files = policy.get("files", {})
    if set(files) != {v for k, v in values.items() if k != "OPENCODE_OWNER_EVIDENCE"}:
        raise ValueError("observer policy file bindings are incomplete")
    for filename, expected_sha in files.items():
        if hashlib.sha256(read_owned(filename)).hexdigest() != expected_sha:
            raise ValueError("observer policy file hash changed")
    epoch = json.loads(read_owned(values["OPENCODE_OWNER_EVIDENCE_EPOCH"], private=True))
    owner = epoch.get("owner", {})
    db = expected.stat()
    if (owner.get("native_database") != str(expected) or owner.get("native_database_device") != db.st_dev or
            owner.get("native_database_inode") != db.st_ino or
            owner.get("operator_binding_sha256") != files[values["OPENCODE_OWNER_EVIDENCE_VALIDATORS"]] or
            owner.get("scope_bindings_sha256") != files[values["OPENCODE_OWNER_EVIDENCE_BINDINGS"]]):
        raise ValueError("observer origin or database identity changed")
    for key, value in values.items():
        if key in env and env[key] != value:
            raise ValueError("observer environment conflicts with database policy")
        env[key] = value
    return env


if __name__ == "__main__":
    try:
        environment = apply(select_code_manifest(os.environ))
        target = Path(__file__).resolve().with_name("xclip.py")
        if not target.is_file():
            raise ValueError("managed runtime target missing")
        os.execve(sys.executable, [sys.executable, str(target), *sys.argv[1:]], environment)
    except (OSError, ValueError, TypeError, KeyError):
        print("OpenCode observer policy could not be verified; service was not started.", file=sys.stderr)
        raise SystemExit(78)
