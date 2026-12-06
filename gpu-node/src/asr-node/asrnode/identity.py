"""Model identity (PROTOCOL 4.1): what exactly produced a piece of text."""
from __future__ import annotations

import hashlib
import os
import time
from typing import Any

from . import protocol as P

MISSING = "0" * 64  # stands for "no such file": never the digest of real bytes


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


def model_manifest(model_dir: str) -> tuple[list[tuple[str, int, str]], str]:
    """Every file under the model directory as (path, size, sha256), and the
    sha256 of the sorted `path<TAB>size<TAB>sha256` lines. Hidden entries
    (download caches, the `.revision` note) are not part of the model."""
    rows: list[tuple[str, int, str]] = []
    for folder, dirs, files in os.walk(model_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            path = os.path.join(folder, name)
            rows.append((os.path.relpath(path, model_dir).replace(os.sep, "/"), os.path.getsize(path), file_sha256(path)))
    rows.sort()
    text = "".join(f"{path}\t{size}\t{digest}\n" for path, size, digest in rows)
    return rows, hashlib.sha256(text.encode("utf-8")).hexdigest()


def code_sha256(package_dir: str | None = None) -> str:
    """Digest of the daemon's Python sources (path and content of every .py file)."""
    package_dir = package_dir or os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha256()
    for folder, dirs, files in os.walk(package_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            if name.endswith(".py"):
                path = os.path.join(folder, name)
                digest.update(os.path.relpath(path, package_dir).replace(os.sep, "/").encode() + b"\0")
                digest.update(file_sha256(path).encode() + b"\n")
    return digest.hexdigest()


def lock_sha256(lock_path: str | None) -> str:
    """Digest of the pinned dependency list; MISSING when there is none, so an
    unpinned environment is visible in the identity instead of looking pinned."""
    if lock_path and os.path.isfile(lock_path):
        return file_sha256(lock_path)
    return MISSING


def runtime_sha256(code: str, lock: str) -> str:
    return hashlib.sha256((code + lock).encode()).hexdigest()


def build(tier: str, engine: str, model: str, model_revision: str, manifest_sha256: str, code: str, lock: str,
          dtype: str, device: dict[str, Any], decoding: dict[str, Any], timestamp_basis: str) -> dict[str, Any]:
    assert timestamp_basis in P.TIMESTAMP_BASES
    record: dict[str, Any] = {
        "tier": tier,
        "engine": engine,
        "model": model,
        "model_revision": model_revision,
        "model_manifest_sha256": manifest_sha256,
        "code_sha256": code,
        "lock_sha256": lock,
        "dtype": dtype,
        "device": device,
        "decoding": decoding,
        "timestamp_basis": timestamp_basis,
    }
    record["digest"] = P.identity_digest(record)
    record["loaded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return record
