"""Publish actual production T0 only for an already loaded immutable rc7 owner.

Prepared tooling; execution requires --execute. The owner must already have
the eventual receipt path configured, with no receipt present yet. This tool
never installs/restarts OpenCode or changes provider/model routing.
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from readiness import native_get, process, sha, digest, REGISTRATION


def readonly_rows(path, query):
    with sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True) as db:
        return db.execute(query).fetchall()


def fresh_database(path, tables):
    path = Path(path)
    if not path.exists():
        return
    if path.is_symlink() or not path.is_file():
        raise ValueError("ordinary_fresh_database_required")
    present = {x[0] for x in readonly_rows(path, "SELECT name FROM sqlite_master WHERE type='table'")}
    selected = set(tables)&present if tables is not None else {x for x in present if not x.startswith("sqlite_")}
    for table in selected:
        quoted = '"'+table.replace('"', '""')+'"'
        if readonly_rows(path, "SELECT count(*) FROM "+quoted)[0][0]:
            raise ValueError("production_must_not_import_pre_t0_corpus")


def atomic_receipt(output, raw):
    output = Path(output)
    temporary = output.with_name(output.name+".prepared-"+str(os.getpid()))
    with open(os.open(temporary, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o400), "wb") as file:
        file.write(raw); file.flush(); os.fsync(file.fileno())
    try:
        os.link(temporary, output)
    finally:
        temporary.unlink()
    fd = os.open(output.parent, os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(release, expected_manifest, expected_owner, tests_path, config, output, operator, scope_bindings, execute=False):
    release = Path(release).absolute()
    output = Path(output).absolute()
    if output.exists() or output.parent.resolve() != output.parent:
        raise ValueError("fresh_physical_t0_receipt_required")
    spec = importlib.util.spec_from_file_location("production_release", release/"tools/release.py")
    if not (release/"tools/release.py").is_file():
        # The packaged tool target is explicit in rc7 release inputs; support the
        # repository-shaped target as well without falling back to dirty source.
        spec = importlib.util.spec_from_file_location("production_release", release/"production/tools/release.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.REL = release.parent
    with contextlib.redirect_stdout(io.StringIO()):
        if not tool.verify(release.name):
            raise ValueError("immutable_release_verification_failed")
    manifest = json.loads((release/"MANIFEST.json").read_text())
    if sha(release/"MANIFEST.json") != expected_manifest or not manifest["version"].startswith("1.0.0-rc7-"):
        raise ValueError("expected_rc7_manifest_required")
    tests = json.loads(Path(tests_path).read_text())
    if (tests.get("status") != "PASS" or tests.get("artifact_manifest_sha256") != expected_manifest
            or tests.get("tested_from_artifact") is not True):
        raise ValueError("packaged_artifact_tests_required")
    sys.path.insert(0, str(release))
    from engmem import config as C, epoch as E
    from engmem.privacy import POLICY_VERSION
    from engmem.scope import FIELDS
    cfg = C.load(config)
    if cfg.get("trusted_memory_epoch") != str(output):
        raise ValueError("owner_and_capture_must_share_actual_epoch_path")
    registration_path=Path(cfg['opencode']['registry']).absolute()
    if registration_path.resolve()!=registration_path or not registration_path.is_file():raise ValueError('explicit_physical_native_registration_required')
    registration = json.loads(registration_path.read_text())
    if registration_path.stat().st_mode & 0o077:
        raise ValueError("private_native_registration_required")
    info = native_get(registration, "/api/info")
    owner = process(info["pid"])
    if (owner["pid"] != registration["pid"] or owner["exe_sha256"] != info["build"]["sha256"]
            or owner["exe_sha256"] != expected_owner
            or owner["exe_sha256"] not in manifest["files"].values()):
        raise ValueError("loaded_owner_must_be_packaged_rc7_owner")
    db = Path(cfg["opencode"]["db"]).absolute()
    if str(db) not in owner["db_fds"]:
        raise ValueError("owner_must_hold_the_configured_native_database")
    required = {"OPENCODE_OWNER_EVIDENCE": "1", "OPENCODE_OWNER_EVIDENCE_EPOCH": str(output),
                "OPENCODE_OWNER_EVIDENCE_VALIDATORS": str(Path(operator).absolute()),
                "OPENCODE_OWNER_EVIDENCE_BINDINGS": str(Path(scope_bindings).absolute())}
    environment = {}
    for item in Path(f'/proc/{owner["pid"]}/environ').read_bytes().split(b"\0"):
        key, separator, value = item.partition(b"=")
        if separator and key.decode(errors="ignore") in required:
            environment[key.decode()] = value.decode()
    if environment != required:
        raise ValueError("owner_observer_must_be_armed_for_this_production_epoch")
    for path in (operator, scope_bindings):
        p = Path(path).absolute()
        if p.resolve() != p or not p.is_file() or p.stat().st_mode & 0o077:
            raise ValueError("private_physical_operator_configuration_required")
    bindings = json.loads(Path(scope_bindings).read_text())
    if not bindings or any(not set(FIELDS) <= set(value.get("scope", {})) for value in bindings.values()):
        raise ValueError("complete_full_scope_production_bindings_required")
    namespace = cfg["hindsight"]["service_instance_id"]
    generation = cfg["sop"].get("generation")
    if not namespace.startswith("engmem-prod-") or not isinstance(generation, str) or not generation.startswith("engmem-prod-"):
        raise ValueError("fresh_production_engine_and_skill_generations_required")
    fresh_database(Path(cfg["state_dir"])/"store.db", ("evidence", "sessions", "episodes", "admission", "deliveries"))
    if cfg["sop"].get("ledger_path"):
        fresh_database(cfg["sop"]["ledger_path"], ("versions", "events"))
    if cfg["sop"].get("tencent", {}).get("data_root"):
        fresh_database(Path(cfg["sop"]["tencent"]["data_root"])/"skills.db", None)
    # Accounting is reused rather than silently creating/refunding a new ledger.
    for name in ("job_ledger_path", "accounting_database_path"):
        p = Path(cfg["llm_gate"][name]).absolute()
        if p.resolve() != p or not p.is_file() or p.stat().st_size == 0:
            raise ValueError("persistent_existing_budget_ledgers_required")
    if native_get(registration, "/api/session/active")["data"]:
        raise ValueError("native_owner_must_be_idle_at_t0_publication")
    cursors = dict(readonly_rows(db, "SELECT aggregate_id,seq FROM event_sequence WHERE aggregate_id LIKE 'ses_%'"))
    t0 = int(time.time()*1000)
    receipt = E.create(t0_unix_ms=t0, mode="PRODUCTION", owner={
        **{k: owner[k] for k in ("pid", "start_ticks", "exe_sha256")}, "binary_sha256": owner["exe_sha256"],
        "api_version": info["version"], "service_generation": registration.get("id"),
        "native_database": str(db), "native_database_device": db.stat().st_dev, "native_database_inode": db.stat().st_ino,
        "operator_binding_sha256": sha(operator), "scope_bindings_sha256": sha(scope_bindings)},
        memory_release={"mode": "PRODUCTION", "version": manifest["version"],
                        "source_commit": manifest["source_commit"], "manifest_sha256": expected_manifest},
        privacy_policy=POLICY_VERSION, schema_version=3,
        capture_cursor_start={"kind": "native_owner_event_boundary", "native_event_sequences": cursors},
        scope_policy={"kind": "explicit_owner_attested_scopes", "fields": list(FIELDS),
                      "binding_sha256": sha(scope_bindings), "scopes": {k:v["scope"] for k,v in bindings.items()}},
        hindsight_namespace=namespace, sop_generation=generation,
        code_provider_generation={"mode": "production_lsp_compiler", "artifact_manifest_sha256": expected_manifest,
            "code_files_sha256": digest({k:v for k,v in manifest["files"].items() if k.startswith("engmem/code/")})})
    raw = (json.dumps(receipt, indent=2)+"\n").encode()
    if len(raw) > 256*1024:
        raise ValueError("native_owner_epoch_receipt_budget")
    if not execute:
        return {"status": "DRY_RUN_T0_NOT_PUBLISHED", "owner": owner, "model_calls": 0}
    # Recheck the exact process and native idle immediately before publication.
    if process(owner["pid"]) != owner or native_get(registration, "/api/session/active")["data"]:
        raise ValueError("owner_changed_or_became_active_before_t0")
    # link is atomic and refuses an existing T0; no reader sees partial JSON.
    atomic_receipt(output, raw)
    return {"status": "PRODUCTION_T0_PUBLISHED", "epoch_id": receipt["epoch_id"],
            "receipt": str(output), "receipt_file_sha256": sha(output), "owner": owner,
            "artifact_manifest_sha256": expected_manifest, "model_calls": 0}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("release", "expected-manifest-sha256", "expected-owner-sha256", "artifact-tests", "config", "output", "operator", "scope-bindings"):
        p.add_argument("--"+name, required=True)
    p.add_argument("--execute", action="store_true")
    a = p.parse_args()
    try:
        print(json.dumps(publish(a.release, a.expected_manifest_sha256, a.expected_owner_sha256, a.artifact_tests, a.config,
                                a.output, a.operator, a.scope_bindings, a.execute)))
    except Exception as exc:
        print(json.dumps({"status": "FAIL_T0_PUBLICATION", "error_type": type(exc).__name__}))
        raise SystemExit(1)
