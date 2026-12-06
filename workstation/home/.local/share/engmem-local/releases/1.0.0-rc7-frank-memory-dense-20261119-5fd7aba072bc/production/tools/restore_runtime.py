"""Bootstrap ordinary runtime files from a pinned private recovery bundle.

This setup tool needs only Python's standard library. It never extracts links,
invokes tar's extraction helpers, imports the original memory checkout, or starts
a service. Bootstrap proves archived bytes, not runtime or release qualification.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile

MAX_FILES = 10000
MAX_BYTES = 8 << 30
MAX_JSON = 16 << 20
HEX = re.compile(r"[a-f0-9]{64}\Z")
METADATA = {"private-manifest.json", "receipt.json"}


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def relative(name):
    if (not isinstance(name, str) or not name or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or name.startswith("/") or ".." in name.split("/")
            or PurePosixPath(name).as_posix() != name or name == "."):
        raise ValueError("noncanonical_relative_path")
    return name


def physical(path, *, directory=False):
    path = Path(path).absolute()
    if path.resolve(strict=True) != path:
        raise ValueError("physical_path_required")
    mode = path.lstat().st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        raise ValueError("ordinary_path_required")
    return path


def decode_json(raw):
    if len(raw) > MAX_JSON:
        raise ValueError("manifest_too_large")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs)


def read_json(path):
    with physical(path).open("rb") as handle:
        return decode_json(handle.read(MAX_JSON + 1))


def inventory(root):
    files, directories, total = {}, set(), 0
    pending = [physical(root, directory=True)]
    while pending:
        directory = pending.pop()
        for entry in sorted(directory.iterdir()):
            name = relative(entry.relative_to(root).as_posix())
            mode = entry.lstat().st_mode
            if stat.S_ISDIR(mode):
                directories.add(name)
                pending.append(entry)
            elif stat.S_ISREG(mode):
                total += entry.stat().st_size
                if len(files) >= MAX_FILES or total > MAX_BYTES:
                    raise ValueError("bundle_inventory_limit")
                files[name] = sha(entry)
            else:
                raise ValueError("bundle_links_or_special_files")
    return files, directories


def verify_bundle(bundle, manifest_sha256, receipt_sha256):
    bundle = physical(bundle, directory=True)
    for value in (manifest_sha256, receipt_sha256):
        if not isinstance(value, str) or not HEX.fullmatch(value):
            raise ValueError("explicit_metadata_sha256_required")
    manifest_path = physical(bundle / "private-manifest.json")
    receipt_path = physical(bundle / "receipt.json")
    if sha(manifest_path) != manifest_sha256 or sha(receipt_path) != receipt_sha256:
        raise ValueError("bundle_metadata_pin_mismatch")
    manifest = read_json(manifest_path)
    receipt = read_json(receipt_path)
    expected = manifest["files"]
    if not isinstance(expected, dict) or not expected:
        raise ValueError("bundle_inventory_required")
    for name, digest in expected.items():
        relative(name)
        if name in METADATA or not isinstance(digest, str) or not HEX.fullmatch(digest):
            raise ValueError("invalid_bundle_inventory")
    actual, _ = inventory(bundle)
    if set(actual) != set(expected) | METADATA:
        raise ValueError("bundle_inventory_extras_or_missing")
    if any(actual[name] != digest for name, digest in expected.items()):
        raise ValueError("bundle_file_hash_mismatch")
    return bundle, manifest, receipt


def parents(names):
    return {parent.as_posix() for name in names
            for parent in PurePosixPath(name).parents if parent.as_posix() != "."}


def runtime_manifest(name, raw):
    manifest = decode_json(raw)
    declared = manifest["files"]
    if not isinstance(declared, dict) or not declared or len(declared) >= MAX_FILES:
        raise ValueError("runtime_inventory_required")
    files, executables = {}, set()
    if name == "QUALIFICATION_RUNTIME_MANIFEST.json":
        if (manifest.get("schema") != "engineering-memory-qualification-runtime/1"
                or manifest.get("status") != "QUALIFICATION_RECOVERY_ONLY_NOT_RC7_RELEASE"
                or manifest.get("source_gates_pass") is not False):
            raise ValueError("qualification_manifest_required")
        kind = "QUALIFICATION_RECOVERY_ONLY_NOT_RC7_RELEASE"
        for path, item in declared.items():
            relative(path)
            if (not isinstance(item, dict) or not isinstance(item.get("sha256"), str)
                    or not HEX.fullmatch(item["sha256"])
                    or type(item.get("bytes")) is not int or item["bytes"] < 0
                    or type(item.get("executable")) is not bool):
                raise ValueError("invalid_qualification_file")
            files[path] = {"sha256": item["sha256"], "bytes": item["bytes"]}
            if item["executable"]:
                executables.add(path)
        directories = parents(files)
    elif name == "MANIFEST.json":
        if not isinstance(manifest.get("version"), str) or not manifest["version"].startswith("1.0.0-rc7-"):
            raise ValueError("rc7_manifest_required")
        kind = "RC7_ARCHIVED_BYTES_ONLY_QUALIFICATION_NOT_REEXECUTED"
        for path, digest in declared.items():
            relative(path)
            if not isinstance(digest, str) or not HEX.fullmatch(digest):
                raise ValueError("invalid_release_file")
            files[path] = {"sha256": digest, "bytes": None}
        values = manifest.get("executables", [])
        directory_values = manifest.get("directories")
        if (not isinstance(values, list) or len(set(values)) != len(values)
                or not set(values) <= set(files) or not isinstance(directory_values, list)
                or len(set(directory_values)) != len(directory_values)):
            raise ValueError("invalid_release_inventory")
        executables = set(values)
        directories = {relative(path) for path in directory_values}
        if not parents(files) <= directories or not parents(directories) <= directories:
            raise ValueError("release_parent_directory_missing")
    else:
        raise ValueError("runtime_manifest_name")
    if name in files or set(files) & directories or name in directories:
        raise ValueError("file_directory_inventory_collision")
    return manifest, files, directories, executables, kind


def inspect_archive(archive):
    seen, sizes, digests, explicit_dirs, manifests = set(), {}, {}, set(), {}
    total = 0
    with tarfile.open(archive, "r:*") as handle:
        for member in handle:
            name = relative(member.name)
            if name in seen or len(seen) >= MAX_FILES:
                raise ValueError("duplicate_or_excess_archive_member")
            seen.add(name)
            if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                    or member.linkname or member.issparse()):
                raise ValueError("archive_links_or_special_members")
            if member.isdir():
                if member.size:
                    raise ValueError("nonempty_directory_member")
                explicit_dirs.add(name)
                continue
            if member.size < 0:
                raise ValueError("negative_member_size")
            total += member.size
            if total > MAX_BYTES:
                raise ValueError("archive_byte_limit")
            stream = handle.extractfile(member)
            digest, count = hashlib.sha256(), 0
            chunks = [] if name in ("MANIFEST.json", "QUALIFICATION_RUNTIME_MANIFEST.json") else None
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                count += len(chunk)
                digest.update(chunk)
                if chunks is not None:
                    if count > MAX_JSON:
                        raise ValueError("manifest_too_large")
                    chunks.append(chunk)
            if count != member.size:
                raise ValueError("archive_member_size_mismatch")
            sizes[name], digests[name] = count, digest.hexdigest()
            if chunks is not None:
                manifests[name] = b"".join(chunks)
    if len(manifests) != 1:
        raise ValueError("exactly_one_runtime_manifest_required")
    name, raw = next(iter(manifests.items()))
    manifest, files, directories, executable, kind = runtime_manifest(name, raw)
    if set(sizes) != set(files) | {name} or not explicit_dirs <= directories:
        raise ValueError("archive_inventory_extras_or_missing")
    for path, item in files.items():
        if item["sha256"] != digests[path] or item["bytes"] not in (None, sizes[path]):
            raise ValueError("archive_file_hash_or_size_mismatch")
    return {"manifest": manifest, "manifest_name": name, "files": files,
            "directories": directories, "executables": executable, "kind": kind,
            "digests": digests, "sizes": sizes, "members": seen}


def identity(observed):
    return (observed.st_dev, observed.st_ino, observed.st_size,
            observed.st_mtime_ns, observed.st_ctime_ns)


def restore(bundle, destination, archive_member, manifest_sha256, receipt_sha256):
    os.umask(0o077)
    bundle, private_manifest, receipt = verify_bundle(bundle, manifest_sha256, receipt_sha256)
    relative(archive_member)
    if PurePosixPath(archive_member).parts[0] != "artifacts":
        raise ValueError("ordinary_runtime_artifact_required")
    archive = physical(bundle / archive_member)
    archive_identity = identity(archive.stat())
    archive_sha = sha(archive)
    component = receipt["components"]["artifact:" + archive.name]
    if (private_manifest["files"].get(archive_member) != archive_sha
            or component["sha256"] != archive_sha):
        raise ValueError("archive_receipt_binding_mismatch")
    details = inspect_archive(archive)
    if identity(archive.stat()) != archive_identity or sha(archive) != archive_sha:
        raise ValueError("archive_changed_during_inspection")
    destination = Path(destination).absolute()
    parent = physical(destination.parent, directory=True)
    rc7 = details['kind'] == 'RC7_ARCHIVED_BYTES_ONLY_QUALIFICATION_NOT_REEXECUTED'
    if rc7 and stat.S_IMODE(parent.stat().st_mode) != 0o700:
        raise ValueError('rc7_runtime_requires_private_0700_parent')
    if destination.exists() or destination.is_symlink() or destination.is_relative_to(bundle):
        raise ValueError("fresh_destination_outside_bundle_required")
    report_path = parent / (destination.name + ".bootstrap.json")
    if report_path.exists() or report_path.is_symlink():
        raise ValueError("fresh_bootstrap_receipt_required")
    destination.mkdir(mode=0o700)
    for directory in sorted(details["directories"], key=lambda p: (p.count("/"), p)):
        (destination / directory).mkdir(mode=0o700)
    seen, total = set(), 0
    with archive.open("rb") as archive_file, tarfile.open(fileobj=archive_file, mode="r:*") as handle:
        if identity(os.fstat(archive_file.fileno())) != archive_identity:
            raise ValueError("archive_identity_changed_before_copy")
        for member in handle:
            name = relative(member.name)
            if name not in details["members"]:
                raise ValueError("unexpected_archive_member_during_copy")
            if name in seen or len(seen) >= MAX_FILES:
                raise ValueError("duplicate_or_excess_archive_member_during_copy")
            seen.add(name)
            if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                    or member.linkname or member.issparse()):
                raise ValueError("archive_links_or_special_members_during_copy")
            if member.isdir():
                if member.size or name not in details["directories"]:
                    raise ValueError("unexpected_archive_directory_during_copy")
                continue
            if name not in details["sizes"] or member.size != details["sizes"][name]:
                raise ValueError("unexpected_archive_file_or_size_during_copy")
            total += member.size
            if total > MAX_BYTES:
                raise ValueError("archive_byte_limit_during_copy")
            target = destination / name
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            count = 0
            with os.fdopen(os.open(target, flags, 0o600), "wb") as output:
                stream = handle.extractfile(member)
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    count += len(chunk)
                    if count > details["sizes"][name]:
                        raise ValueError("archive_stream_size_limit_during_copy")
                    output.write(chunk)
            if count != details["sizes"][name]:
                raise ValueError("archive_stream_size_mismatch_during_copy")
            target.chmod((0o555 if name in details['executables'] else 0o444) if rc7
                         else (0o500 if name in details['executables'] else 0o400))
            if sha(target) != details["digests"][name] or target.stat().st_size != details["sizes"][name]:
                raise ValueError("copied_runtime_hash_or_size_mismatch")
        if seen != details["members"]:
            raise ValueError("archive_inventory_changed_during_copy")
        if identity(os.fstat(archive_file.fileno())) != archive_identity:
            raise ValueError("archive_changed_during_copy")
    copied, directories = inventory(destination)
    if copied != details["digests"] or directories != details["directories"]:
        raise ValueError("copied_runtime_inventory_mismatch")
    verify_bundle(bundle, manifest_sha256, receipt_sha256)
    if sha(archive) != archive_sha:
        raise ValueError("archive_changed_during_restore")
    if rc7:
        # Preserve the exact installed immutable contract within a private
        # recovery parent. Freeze only after all copied bytes/bundle checks.
        for directory in sorted(details['directories'],key=lambda p:(p.count('/'),p),reverse=True):
            (destination/directory).chmod(0o555)
        destination.chmod(0o555)
    report = {"status": "PASS_RUNTIME_BOOTSTRAP_BYTES_ONLY", "finished": datetime.now(timezone.utc).isoformat(),
              "bundle": str(bundle), "private_manifest_sha256": manifest_sha256,
              "snapshot_receipt_sha256": receipt_sha256, "archive_member": archive_member,
              "archive_sha256": archive_sha, "destination": str(destination),
              "runtime_manifest_name": details["manifest_name"],
              "runtime_manifest_sha256": details["digests"][details["manifest_name"]],
              "runtime_kind": details["kind"], "files": len(copied), "bytes": sum(details["sizes"].values()),
              "source_tree_sha256": details["manifest"].get("source_tree_sha256"),
              "qualification_owner_sha256": details["manifest"].get("qualification_owner_sha256"),
              "trust_epoch_id": details["manifest"].get("trust_epoch_id"),
              "bootstrap_driver_sha256": sha(__file__), "models_called": 0, "services_started": False,
              "runtime_qualification": "NOT_EXECUTED_BY_BOOTSTRAP", "latest_production_qualification": False,
              "original_memory_source_fallback": False,
              "external_dependencies": ["existing Python and CPU runtime libraries", "OS and Docker daemon for subsequent service restores",
                                        "original user project paths and Git HEAD for subsequent scope checks"],
              "filesystem_concurrency_assumption": "private bundle and fresh target remain owned exclusively by the restoring user"}
    with report_path.open("x") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    report_path.chmod(0o600)
    return report_path, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--archive-member", required=True)
    parser.add_argument("--expected-private-manifest-sha256", required=True)
    parser.add_argument("--expected-receipt-sha256", required=True)
    args = parser.parse_args()
    try:
        path, result = restore(args.bundle, args.destination, args.archive_member,
                               args.expected_private_manifest_sha256, args.expected_receipt_sha256)
        print(json.dumps({"receipt": str(path), "status": result["status"], "files": result["files"]}))
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        print(json.dumps({"status": "FAIL_RUNTIME_BOOTSTRAP", "error_type": type(exc).__name__}))
        raise SystemExit(1)
