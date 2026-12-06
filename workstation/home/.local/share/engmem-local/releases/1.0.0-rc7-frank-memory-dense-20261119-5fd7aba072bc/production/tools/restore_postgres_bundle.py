"""Restore the pinned bundle into a new PG without a live source dependency.

The orchestration uses stdlib and primitives imported from the extracted,
manifest-verified runtime. Its separate driver hash is recorded; a historical
archive is never silently patched. No original PG, job ledger, API or model is
read or started. This tool starts and stops only its newly owned PG container.
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import uuid


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def setup(runtime, bootstrap_receipt):
    bootstrap = load("restore_runtime_setup", Path(__file__).with_name("restore_runtime.py"))
    runtime = bootstrap.physical(runtime, directory=True)
    receipt = bootstrap.read_json(bootstrap_receipt)
    if receipt.get("status") != "PASS_RUNTIME_BOOTSTRAP_BYTES_ONLY" or receipt.get("destination") != str(runtime):
        raise ValueError("exact_runtime_bootstrap_receipt_required")
    manifest_path = runtime / receipt["runtime_manifest_name"]
    if bootstrap.sha(manifest_path) != receipt["runtime_manifest_sha256"]:
        raise ValueError("copied_runtime_manifest_changed")
    with manifest_path.open("rb") as handle:
        _, files, _, _, _ = bootstrap.runtime_manifest(receipt["runtime_manifest_name"], handle.read(bootstrap.MAX_JSON + 1))
    for name, item in files.items():
        path = bootstrap.physical(runtime / name)
        if bootstrap.sha(path) != item["sha256"]:
            raise ValueError("copied_runtime_file_changed")
    original_root = Path(__file__).resolve().parents[2]
    sys.path[:] = [str(runtime), *[entry for entry in sys.path
        if entry and (not Path(entry).absolute().is_relative_to(original_root)
                      or Path(entry).absolute().is_relative_to(runtime))]]
    sys.dont_write_bytecode = True
    driver = load("copied_restore_primitives", runtime / "production/attempt4/hindsight/restore_drill.py")
    for name, module in sys.modules.items():
        if name == "engmem" or name.startswith("engmem."):
            if not Path(module.__file__).resolve().is_relative_to(runtime):
                raise ValueError("original_memory_source_import_forbidden")
    return bootstrap, driver, receipt


def document_readback(driver, container, descriptor, bundle):
    """Compare canonical acknowledged metadata to actual restored PG rows."""
    # These table fingerprints were sealed with the dump and compared in full
    # after its restore. A database name is not its Hindsight SQL schema.
    fingerprints = descriptor.get("postgres", {}).get("row_fingerprints")
    if not isinstance(fingerprints, dict):
        raise ValueError("restored_document_table_fingerprints_required")
    schemas = []
    for table in fingerprints:
        if not isinstance(table, str):
            raise ValueError("restored_document_table_identifier_required")
        if table.endswith(".documents"):
            schema = table[:-len(".documents")]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", schema):
                raise ValueError("restored_document_schema_identifier_required")
            schemas.append(schema)
    if len(schemas) != 1:
        raise ValueError("unique_restored_document_schema_required")
    schema = schemas[0]
    def query(statement):
        result = driver.command(["docker", "exec", "-i", container, "psql", "-X", "-A", "-t", "-v",
                                 "ON_ERROR_STOP=1", "-U", descriptor["user"], "-d", descriptor["database"]],
                                input=statement, text=True, stdout=subprocess.PIPE)
        if len(result.stdout) > 8 << 20:
            raise ValueError("restore_readback_limit")
        return json.loads(result.stdout)
    # JSON row projection is handled in memory; no document content or model text
    # is written to receipts. Hindsight stores the canonical metadata unchanged.
    rows = query(f'''SELECT coalesce(json_agg(json_build_object('bank_id',bank_id,'id',id,'metadata',retain_params->'metadata')), '[]'::json)
                     FROM "{schema}".documents;''')
    actual = {(row["bank_id"], row["id"]): row["metadata"] for row in rows}
    with sqlite3.connect((bundle / "canonical.db").as_uri() + "?mode=ro", uri=True) as db:
        acknowledged = db.execute("SELECT document_id,payload_hash,body_json,receipt_json FROM deliveries WHERE action='retain' AND state='acked'").fetchall()
    expected = []
    for document_id, payload_hash, body_json, receipt_json in acknowledged:
        body, delivery_receipt = json.loads(body_json), json.loads(receipt_json)
        bank = delivery_receipt.get("bank_id")
        if bank:
            expected.append((bank, document_id, payload_hash, body["metadata"]))
    if not expected:
        raise ValueError("actual_acknowledged_document_bindings_required")
    for bank, document_id, payload_hash, metadata in expected:
        row = actual.get((bank, document_id))
        if not isinstance(row, dict) or row.get("payload_hash") != payload_hash:
            raise ValueError("restored_canonical_document_missing")
        if row.get("trust_epoch_id") != metadata.get("trust_epoch_id") or row.get("revision") != metadata.get("revision"):
            raise ValueError("restored_document_epoch_or_owner_revision_changed")
        for key, value in metadata.items():
            encoded = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if value is not None and row.get(key) != encoded:
                raise ValueError("restored_document_metadata_changed")
    return {"status": "PASS_ACTUAL_PG_CANONICAL_DOCUMENT_NAMESPACE_AND_OWNER_METADATA",
            "database": descriptor["database"], "schema": schema,
            "acknowledged_documents_checked": len(expected), "bank_namespaces_checked": len({r[0] for r in expected}),
            "document_epoch_and_revision_exact": True, "all_canonical_metadata_exact": True,
            "raw_document_or_model_text_persisted": False}


def restore(bundle, runtime, bootstrap_receipt, output):
    os.umask(0o077)
    tool, driver, bootstrap_receipt_data = setup(runtime, bootstrap_receipt)
    bundle, _, snapshot = tool.verify_bundle(bundle, bootstrap_receipt_data["private_manifest_sha256"],
                                             bootstrap_receipt_data["snapshot_receipt_sha256"])
    descriptor = driver.bundle_descriptor(bundle)
    out = Path(output).absolute()
    tool.physical(out.parent, directory=True)
    if out.exists() or out.is_symlink() or out.is_relative_to(bundle) or out.is_relative_to(Path(runtime)):
        raise ValueError("fresh_private_restore_output_outside_bundle_runtime_required")
    out.mkdir(mode=0o700)
    private = out / "private"
    private.mkdir(mode=0o700)
    run_id = uuid.uuid4().hex
    network = "engmem-bundle-pg-" + run_id[:12]
    name = network
    image = descriptor["postgres"]["image_sha256"]
    expected = descriptor["postgres"]["row_fingerprints"]
    report = {"status": "RESTORE_RUNNING", "started": datetime.now(timezone.utc).isoformat(),
              "bundle": str(bundle), "epoch_id": snapshot["epoch_id"], "runtime": str(Path(runtime).absolute()),
              "bootstrap_receipt_sha256": tool.sha(bootstrap_receipt), "new_driver_sha256": tool.sha(__file__),
              "copied_pg_primitives_sha256": tool.sha(Path(driver.__file__)),
              "copied_snapshot_helper_sha256": tool.sha(Path(driver.snapshot_tool.__file__)),
              "copied_memory_imports": {name: {"path": str(Path(module.__file__).resolve().relative_to(Path(runtime).absolute())),
                                                  "sha256": tool.sha(module.__file__)}
                                        for name, module in sys.modules.items() if name == "engmem" or name.startswith("engmem.")},
              "source_of_expected_rows": "PINNED_PRE_DELETION_BUNDLE_RECEIPT",
              "original_pg_or_job_ledger_read": False, "original_memory_source_fallback": False,
              "models_called": 0, "api_started": False, "production_restored": False,
              "historical_archive_modified": False, "restore_image_sha256": image}
    def save():
        (out / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    save()
    created, network_created = None, False
    try:
        observed_image = json.loads(driver.command(["docker", "image", "inspect", descriptor["image"]], stdout=subprocess.PIPE, text=True).stdout)[0]
        if observed_image["Id"] != image:
            raise ValueError("pinned_local_pg_image_required")
        driver.snapshot_tool.copy_file(bundle / "hindsight.dump", private / "hindsight.dump")
        driver.snapshot_tool.copy_file(bundle / "jobs.db", private / "jobs.db")
        jobs = driver.JobLedger(private / "jobs.db", allowed_root=private)
        before_jobs, job_rows = jobs.summary(), driver.sqlite_records(private / "jobs.db")
        if before_jobs["states"].get("ACTIVE", 0) or before_jobs["inflight_calls"]:
            raise ValueError("bundled_jobs_must_be_quiescent")
        env = private / "restore.env"
        env.write_text("POSTGRES_USER=" + descriptor["user"] + "\nPOSTGRES_DB=" + descriptor["database"]
                       + "\nPOSTGRES_PASSWORD=" + secrets.token_hex(32) + "\n")
        data = private / "pg"
        data.mkdir(mode=0o700)
        driver.command(["docker", "network", "create", "--internal", "--label", "engmem.restore=" + run_id, network], stdout=subprocess.DEVNULL)
        network_created = True
        created = driver.command(["docker", "run", "-d", "--pull=never", "--name", name,
            "--label", "engmem.restore=" + run_id, "--network", network, "--cpus", ".5", "--memory", "384m",
            "--memory-swap", "384m", "--pids-limit", "128", "--security-opt", "no-new-privileges:true",
            "--env-file", str(env), "-v", str(data) + ":/var/lib/postgresql/data", descriptor["image"]],
            stdout=subprocess.PIPE, text=True).stdout.strip()
        target = driver.inspect(created)
        if target["Id"] != created or target["Image"] != image or target["Config"]["Labels"].get("engmem.restore") != run_id:
            raise ValueError("fresh_pg_identity_mismatch")
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            probe = subprocess.run(["docker", "exec", created, "pg_isready", "-h", "127.0.0.1", "-U",
                                    descriptor["user"], "-d", descriptor["database"]],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
            if probe.returncode == 0:
                break
            time.sleep(.3)
        else:
            raise TimeoutError("fresh_pg_not_ready")
        with (private / "hindsight.dump").open("rb") as data_in, (private / "restore.stderr").open("wb") as errors:
            result = subprocess.run(["docker", "exec", "-i", created, "pg_restore", "-U", descriptor["user"],
                                     "-d", descriptor["database"], "--exit-on-error", "--no-owner"],
                                    stdin=data_in, stdout=subprocess.DEVNULL, stderr=errors, timeout=90)
        if result.returncode:
            raise RuntimeError("fresh_pg_restore_failed")
        restored = driver.fingerprint(created, descriptor["user"], descriptor["database"])
        if restored != expected:
            raise ValueError("bundle_pg_complete_row_fingerprints_mismatch")
        report["document_readback"] = document_readback(driver, created, descriptor, bundle)
        for job_id, *_ in job_rows["jobs"]:
            job = jobs.get(job_id)
            if job["status"] in ("COMPLETED", "AMBIGUOUS", "CANCELLED", "BUDGET_EXHAUSTED", "FAILED"):
                try:
                    jobs.checkpoint(job_id)
                except driver.JobStopped:
                    pass
                else:
                    raise ValueError("restored_terminal_job_reopened")
            limits = {**job["spec"]["limits"], "max_calls": job["spec"]["limits"]["max_calls"] + 1}
            try:
                jobs.create(job_id, job["bank_id"], job["kind"], limits, job["request_hash"], scope_hash=job["spec"]["scope_hash"])
            except ValueError:
                pass
            else:
                raise ValueError("restored_job_budget_increased")
        if driver.sqlite_records(private / "jobs.db") != job_rows or jobs.summary() != before_jobs:
            raise ValueError("restored_job_rows_changed")
        tool.verify_bundle(bundle, bootstrap_receipt_data["private_manifest_sha256"], bootstrap_receipt_data["snapshot_receipt_sha256"])
        report.update(status="PASS_INDEPENDENT_BUNDLE_PG_AND_JOB_RESTORE", restored_tables=restored,
                      restored_container_id=created, jobs=before_jobs, terminal_jobs_cannot_reopen=True,
                      immutable_limits_cannot_refund=True, job_rows_exact=True, source_bundle_unchanged=True)
    except BaseException as exc:
        report.update(status="FAIL_INDEPENDENT_BUNDLE_PG_RESTORE", error_type=type(exc).__name__)
        raise RuntimeError("bundle_pg_restore_failed:" + type(exc).__name__) from None
    finally:
        if created:
            target = driver.inspect(created)
            if target["Id"] == created and target["Image"] == image and target["Config"]["Labels"].get("engmem.restore") == run_id:
                driver.command(["docker", "stop", "-t", "10", created], stdout=subprocess.DEVNULL)
                report["restore_stopped"] = not driver.inspect(created)["State"]["Running"]
        if network_created:
            observed = json.loads(driver.command(["docker", "network", "inspect", network], stdout=subprocess.PIPE, text=True).stdout)[0]
            if observed.get("Labels", {}).get("engmem.restore") == run_id:
                driver.command(["docker", "network", "rm", network], stdout=subprocess.DEVNULL)
                report["isolated_network_removed"] = True
        report["finished"] = datetime.now(timezone.utc).isoformat()
        save()
        print(json.dumps({"receipt": str(out / "result.json"), "status": report["status"], "models_called": 0}))
    return out / "result.json"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("bundle", "runtime", "bootstrap-receipt", "output"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    try:
        restore(args.bundle, args.runtime, args.bootstrap_receipt, args.output)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "FAIL_INDEPENDENT_BUNDLE_PG_RESTORE", "error_type": type(exc).__name__}))
        raise SystemExit(1)
