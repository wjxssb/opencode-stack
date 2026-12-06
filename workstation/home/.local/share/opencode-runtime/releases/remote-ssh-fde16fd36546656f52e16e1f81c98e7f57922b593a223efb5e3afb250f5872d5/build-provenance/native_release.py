#!/usr/bin/env python3
"""Freeze, compile, and stage Remote SSH core; never changes current or services."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

TASK = Path(__file__).resolve().parents[1]
IGNORE = {".git", "node_modules", ".turbo", "dist", "dist-build", "dist-test", "build", "__pycache__"}
MANIFEST = "ssh-release-manifest.json"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_record(path):
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("ordinary_file_required: " + str(path))
    digest = sha(path)
    after = path.stat()
    key = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    if key(before) != key(after):
        raise ValueError("file_changed_during_inventory: " + str(path))
    return {"sha256": digest, "size": after.st_size, "mode": stat.S_IMODE(after.st_mode)}


def private_json(path, value):
    with open(path, "x", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600)) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def source_inventory(root, ignored=IGNORE):
    files = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in ignored and not (Path(directory) / name).is_symlink())
        for name in sorted(names):
            path = Path(directory) / name
            if name in ignored or path.is_symlink() or name.endswith((".tsbuildinfo", ".pyc")):
                continue
            row = file_record(path)
            files[path.relative_to(root).as_posix()] = {"sha256": row["sha256"], "mode": row["mode"]}
    return files


def release_inventory(root):
    files, links = [], []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative == MANIFEST:
            continue
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            if os.path.isabs(target) or not path.resolve(strict=True).is_relative_to(root):
                raise ValueError("nonportable_release_link: " + relative)
            links.append({"path": relative, "target": target})
        elif stat.S_ISREG(mode):
            files.append({"path": relative, **file_record(path)})
        elif not stat.S_ISDIR(mode):
            raise ValueError("special_release_file: " + relative)
    body = {"schema": "opencode.ssh.release.v1", "executable": "libexec/opencode", "files": files, "symlinks": links}
    return {**body, "digest": hashlib.sha256(canonical(body)).hexdigest()}


def additional_inputs(source, compiler):
    acp = source / "vendor/acp-kernel/dist"
    opentui = (source / "packages/tui/node_modules/@opentui/core").resolve(strict=True)
    if not acp.is_dir() or not (opentui / "index.bun.js").is_file():
        raise ValueError("prepared_acp_and_patched_opentui_inputs_required")
    return {
        "compiler": {"path": str(compiler), **file_record(compiler)},
        "acpKernelDist": {"root": str(acp), "files": source_inventory(acp, set())},
        "patchedOpenTUI": {"root": str(opentui), "files": source_inventory(opentui, {"node_modules"})},
    }


def stage(base, binary, binding, output, releases):
    base = base.resolve(strict=True)
    expected = json.loads((base / MANIFEST).read_text())
    actual = release_inventory(base)
    if expected != actual:
        raise ValueError("base_release_manifest_mismatch")
    private_json(output / "base-release.json", {"root": str(base), "manifestSha256": sha(base / MANIFEST), "digest": actual["digest"]})
    pending = output / "staged-release"
    subprocess.run(["cp", "-a", "--reflink=auto", "--", str(base), str(pending)], check=True)
    if release_inventory(pending) != actual:
        raise ValueError("copied_base_release_mismatch")
    target = pending / "libexec/opencode"
    if target.is_symlink():
        raise ValueError("native_binary_must_be_regular")
    mode = stat.S_IMODE(target.stat().st_mode)
    target.unlink()
    shutil.copy2(binary, target)
    target.chmod(mode)
    build_root = Path(binding["sourceInventory"]).resolve(strict=True).parent
    provenance = pending / "build-provenance"
    provenance.mkdir(mode=0o700, exist_ok=False)
    proof_sources = {"source-before.json": build_root / "source-before.json",
        "source-after.json": build_root / "source-after.json", "candidate-binding.json": build_root / "binding.json",
        "web-archive.json": build_root / "web-archive.json", "recipe.ts": Path(binding["command"][2]),
        "review.json": TASK / "evidence/native-review.json", "build_native.py": TASK / "ops/build_native.py",
        "native_release.py": Path(__file__).resolve()}
    for name, source in proof_sources.items():
        shutil.copy2(source, provenance / name)
    binding = {**binding, "sourceInventory": "build-provenance/source-before.json", "sourceInventoryBase": "release",
        "sourceInventorySHA256": sha(provenance / "source-before.json"),
        "provenance": {name: sha(provenance / name) for name in proof_sources}}
    old_binding = {"release": str(base), "path": "source-binding.json", "sha256": sha(base / "source-binding.json")}
    (pending / "source-binding.json").unlink()
    private_json(pending / "source-binding.json", {**binding, "previous": old_binding})
    assembly = pending / "runtime-assembly-binding.json"
    if assembly.exists():
        previous = json.loads(assembly.read_text())
        assembly.unlink()
        private_json(assembly, {
            **previous, "sourceDigest": binding["sourceDigest"], "nativeSha256": binding["core"]["binary_sha256"],
            "sourceRootMapping": {"status": "LOCAL_FROZEN_BUILD", "sourceInventory": binding["sourceInventory"], "sourceInventoryBase": "release", "sourceInventorySHA256": binding["sourceInventorySHA256"]},
            "previousAssembly": {"release": str(base), "sha256": sha(base / assembly.name)},
            "activation": "NOT_PERFORMED", "behavioralQualification": "NOT_PROVEN",
        })
    # A base that is itself a staged remote-ssh release carries its own stage record.
    previous_stage = pending / "remote-ssh-stage.json"
    previous_stage_sha = sha(previous_stage) if previous_stage.exists() else None
    if previous_stage_sha:
        previous_stage.unlink()
    private_json(pending / "remote-ssh-stage.json", {
        "schema": "opencode.remote-ssh.stage/v1", "status": "STAGED_NOT_ACTIVATED",
        "base": {"release": str(base), "digest": actual["digest"],
                 **({"stageSha256": previous_stage_sha} if previous_stage_sha else {})},
        "core": binding["core"], "sourceDigest": binding["sourceDigest"],
        "sourceBinding": {"path": "source-binding.json", "sha256": sha(pending / "source-binding.json")},
        "authoritativeManifest": MANIFEST,
        "historicalManifests": ["release-manifest.json", "source-binding.base.json"],
        "legacyManifestPolicy": "Retained historical assembly evidence; ssh-release-manifest.json inventories this release",
        "activation": "NOT_PERFORMED", "behavioralQualification": "NOT_PROVEN",
    })
    manifest = release_inventory(pending)
    mutable = {"libexec/opencode", "source-binding.json", "runtime-assembly-binding.json", "remote-ssh-stage.json"}
    mutable.update("build-provenance/" + name for name in proof_sources)
    old = {row["path"]: row for row in actual["files"] if row["path"] not in mutable}
    new = {row["path"]: row for row in manifest["files"] if row["path"] not in mutable}
    if old != new or actual["symlinks"] != manifest["symlinks"]:
        raise ValueError("unrelated_release_content_changed")
    (pending / MANIFEST).unlink()
    private_json(pending / MANIFEST, manifest)
    if sha(target) != binding["core"]["binary_sha256"] or release_inventory(base) != actual:
        raise ValueError("native_or_base_changed_during_stage")
    releases.mkdir(parents=True, exist_ok=True)
    destination = releases / ("remote-ssh-" + manifest["digest"])
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    pending.rename(destination)
    return {
        "schema": "opencode.remote-ssh.build-stage/v1", "status": "PASS_FROZEN_BUILD_AND_STAGE",
        "release": str(destination), "releaseDigest": manifest["digest"],
        "manifestSha256": sha(destination / MANIFEST), "core": binding["core"],
        "sourceDigest": binding["sourceDigest"], "preservedFiles": len(old), "preservedSymlinks": len(manifest["symlinks"]),
        "baseRelease": str(base), "baseDigest": actual["digest"],
        "activation": "NOT_PERFORMED", "behavioralQualification": "NOT_PROVEN",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.home() / "opencode-remote-ssh-src")
    parser.add_argument("--base", type=Path, default=Path.home() / ".local/share/opencode-runtime/current")
    parser.add_argument("--releases", type=Path, default=Path.home() / ".local/share/opencode-runtime/releases")
    parser.add_argument("--output", type=Path, default=TASK / "build" / str(time.time_ns()))
    parser.add_argument("--version", default="2.0.22+local.remote-ssh.20261014")
    parser.add_argument("--no-stage", action="store_true", help="Freeze and compile; defer full release copying until live acceptance")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    output = args.output.resolve()
    if output.is_relative_to(source):
        raise ValueError("build_evidence_must_be_outside_source")
    output.mkdir(parents=True, mode=0o700)
    compiler = Path(shutil.which("bun")).resolve(strict=True)
    before = source_inventory(source)
    digest = hashlib.sha256(canonical(before)).hexdigest()
    closure = additional_inputs(source, compiler)
    private_json(output / "source-before.json", {"root": str(source), "digest": digest, "files": before, "additionalInputs": closure})
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    build = head[:10] + "-remote-ssh-" + digest[:12]
    env = os.environ | {"OPENCODE_CHANNEL": "latest", "OPENCODE_VERSION": args.version, "OPENCODE_BUILD": build,
                        "NODE_OPTIONS": (os.environ.get("NODE_OPTIONS", "") + " --experimental-strip-types").strip()}
    command = [str(compiler), "run", "script/build.ts", "--single", "--skip-install", "--skip-web-ui", "--outdir=" + str(output / "artifacts")]
    started = time.monotonic()
    with (output / "build.log").open("xb") as log:
        result = subprocess.run(command, cwd=source / "packages/cli", env=env, stdout=log, stderr=subprocess.STDOUT)
    after = source_inventory(source)
    changes = sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))
    closure_after = additional_inputs(source, compiler)
    private_json(output / "source-after.json", {"unchanged": not changes and closure == closure_after, "changes": changes,
                                                "files": after, "additionalInputs": closure_after, "buildExitCode": result.returncode})
    if changes or closure != closure_after:
        raise RuntimeError("source_or_additional_inputs_changed_during_build: " + repr(changes))
    result.check_returncode()
    binary = output / "artifacts/cli-linux-x64/bin/opencode"
    binding = {
        "schema": "opencode.ssh.native-build/v2", "status": "PASS_FROZEN_BUILD", "binary": str(binary),
        "sourceDigest": digest, "sourceInventory": str(output / "source-before.json"),
        "core": {"binary_sha256": sha(binary), "source_commit": build, "version": args.version, "compiled_channel": "latest"},
        "channel": "latest", "reviewedSourceBase": head, "additionalInputsSha256": hashlib.sha256(canonical(closure)).hexdigest(),
        "command": command, "elapsedSeconds": round(time.monotonic() - started, 3),
        "activation": "NOT_PERFORMED", "behavioralQualification": "NOT_PROVEN",
    }
    private_json(output / "binding.json", binding)
    if args.no_stage:
        print(json.dumps({"status": "PASS_FROZEN_BUILD", "binding": str(output / "binding.json"), "binary": str(binary)}), flush=True)
        return
    receipt = stage(args.base, binary, binding, output, args.releases.resolve())
    private_json(output / "receipt.json", receipt)
    print(json.dumps(receipt), flush=True)


if __name__ == "__main__":
    main()
