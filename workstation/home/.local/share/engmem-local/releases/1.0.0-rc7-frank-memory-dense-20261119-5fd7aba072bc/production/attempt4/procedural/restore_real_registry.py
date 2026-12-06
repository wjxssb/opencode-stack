"""Restore an actual full recovery bundle into a fresh pinned Tencent service.

Only readback is exposed to the qualification. Original canonical/native
holdout/lifecycle bytes stay intact. A new private credential is used solely by
this isolated service; no model, source service, or production route is used.
"""
from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import uuid

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[2]
sys.path.insert(0, str(ROOT))

from engmem import epoch as E
from engmem.skills.ledger import Policy, SkillLedger, exact_scope
from engmem.skills.registry import HTTPTransport, SkillProvider, TencentRegistry
from engmem.store import Store, digest


def load_tool(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapshot = load_tool("registry_restore_snapshot", ROOT/"production/tools/full_snapshot.py")
relay_module = load_tool("registry_restore_relay", ROOT/"production/tools/registry_relay.py")
IMAGE = "sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30"
OWNER = "engmem-attempt4-real-registry-restore"


def command(args, timeout=20):
    process = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if process.returncode:
        raise RuntimeError("owned_registry_restore_command_failed")
    return process.stdout.strip()


def inspect(cid):
    return json.loads(command(["docker", "inspect", cid]))[0]


def inventory(bundle):
    expected = json.loads((bundle/"private-manifest.json").read_text())["files"]
    actual = snapshot.file_tree(bundle)
    for name in ("private-manifest.json", "receipt.json"):
        actual.pop(name, None)
    if expected != actual:
        raise ValueError("full_recovery_inventory_changed")
    return expected


def configuration(cfg, epoch):
    sc = cfg.get("sop") or {}
    tc = sc.get("tencent") or {}
    if not sc.get("enabled") or len(tc.get("bindings", [])) != 1:
        raise ValueError("one_actual_registry_scope_required")
    binding = tc["bindings"][0]
    scope = exact_scope(binding.get("scope"))
    identity = {key: binding.get(key) for key in ("team_id", "agent_id", "user_id")}
    if any(not isinstance(value, str) or not value for value in identity.values()):
        raise ValueError("explicit_registry_identity_required")
    if not tc.get("instance_id") or not tc.get("service_id"):
        raise ValueError("actual_registry_instance_and_service_required")
    return {"instance_id": tc["instance_id"], "service_id": tc["service_id"],
            "scope": scope, "identity": identity, "trust_epoch_id": epoch["epoch_id"]}


def denied_old_credential(port, old_token, cfg, row):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    body = {**cfg["identity"], "scope_hash": digest(cfg["scope"]),
            "trust_epoch_id": cfg["trust_epoch_id"], "expected_status": "active",
            "expected_version": row["binding"]["registry_version"],
            "skill_id": row["binding"]["registry_skill_id"]}
    try:
        connection.request("POST", "/v3/skill/get", json.dumps(body),
            {"Authorization": "Bearer "+old_token,
             "x-tdai-service-id": cfg["service_id"], "Content-Type": "application/json"})
        response = connection.getresponse()
        value = json.loads(response.read(192001))
        if response.status != 403 or value.get("data") is not None:
            raise ValueError("old_registry_credential_returned_asset")
        return {"status": "PASS", "http_status": response.status, "asset_returned": False}
    finally:
        connection.close()


def readonly_boundary(port, token, cfg):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("POST", "/v3/skill/create", "{}",
            {"Authorization": "Bearer "+token, "x-tdai-service-id": cfg["service_id"]})
        response = connection.getresponse()
        value = json.loads(response.read(192001))
        if response.status != 404 or value.get("data") is not None:
            raise ValueError("restore_boundary_exposed_publish")
        return {"case": "restore_read_only_boundary_rejects_publish", "status": "PASS",
                "http_status": response.status, "publish_attempts": 0}
    finally:
        connection.close()


def restore(bundle, output):
    os.umask(0o077)
    bundle = Path(bundle).absolute()
    out = Path(output).absolute()
    if bundle.resolve() != bundle or out.parent.resolve() != out.parent or out.exists():
        raise ValueError("fresh_physical_registry_restore_target_required")
    out.relative_to(BASE/"runs")
    expected = inventory(bundle)
    receipt = json.loads((bundle/"receipt.json").read_text())
    cfg = json.loads((bundle/"configuration.json").read_text())
    epoch = E.validate(json.loads((bundle/"epoch.json").read_text()))
    required = {"canonical", "sop_lifecycle", "tencent_registry", "tencent_resources",
                "jobs", "global_budget", "owner"}
    if (receipt.get("schema") != "engineering-memory-full-recovery/1"
            or receipt.get("epoch_id") != epoch["epoch_id"]
            or not required <= set(receipt.get("components", {}))):
        raise ValueError("actual_full_recovery_components_required")
    regcfg = configuration(cfg, epoch)
    if (bundle/"registry-config.json").is_file():
        original = json.loads((bundle/"registry-config.json").read_text())
        if any(original.get(key) != value for key, value in regcfg.items()):
            raise ValueError("registry_configuration_binding_changed")
    old_token = (bundle/"tencent.token").read_text().strip()
    if len(old_token) < 32:
        raise ValueError("qualified_registry_credential_required")
    out.mkdir(mode=0o700, parents=True)
    private = out/"private"
    private.mkdir(mode=0o700)
    runtime = private/"runtime"
    runtime.mkdir(mode=0o700)
    data = private/"registry"
    data.mkdir(mode=0o700)
    for name in ("registry_server.ts", "package.json"):
        snapshot.copy_file(BASE/name, runtime/name)
    facade_sha = snapshot.sha(runtime/"registry_server.ts")
    local_paths = {"canonical": private/"canonical.db", "sop_lifecycle": private/"sop.db",
                   "tencent_registry": data/"skills.db"}
    for name, target in local_paths.items():
        snapshot.copy_file(bundle/(name+".db"), target)
        component = receipt["components"][name]
        if (snapshot.sha(target) != component["sha256"]
                or snapshot.sql_fingerprint(target) != component["tables"]):
            raise ValueError("restored_registry_database_changed")
    snapshot.copy_tree(bundle/"tencent_resources", data/"resources")
    resources_before = snapshot.file_tree(data/"resources")
    if resources_before != snapshot.file_tree(bundle/"tencent_resources"):
        raise ValueError("restored_registry_resources_changed")
    token = secrets.token_urlsafe(40)
    keyfile = private/"registry.token"
    with open(os.open(keyfile, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), "w") as file:
        file.write(token)
    configfile = private/"registry-config.json"
    snapshot.private_json(configfile, regcfg)
    run_id = uuid.uuid4().hex[:12]
    network = "engmem-attempt4-registry-restore-"+run_id
    name = network
    result = {"schema": "engineering-memory-tencent-service-restore/1", "status": "IN_PROGRESS",
              "epoch_id": epoch["epoch_id"], "source_fixture_only": False, "model_calls": 0,
              "execution_authority": False, "production_restored": False,
              "bundle_receipt_sha256": snapshot.sha(bundle/"receipt.json"),
              "bundle_inventory_sha256": digest(expected), "restored_from_full_snapshot": True,
              "facade_sha256": facade_sha, "source_image": IMAGE, "checks": []}
    cid = None
    relay = None
    store = None
    ledger = None
    created_network = False
    try:
        store = Store(local_paths["canonical"], readonly=True)
        store.bind_trusted_epoch(epoch, verify_only=True)
        ledger = SkillLedger(local_paths["sop_lifecycle"], store,
            policy=Policy(**cfg["sop"].get("validation_policy", {})), readonly=True)
        active = ledger.db.execute("SELECT skill_id,version FROM versions WHERE state='ACTIVE'").fetchall()
        eligible = ledger.eligible(regcfg["scope"])
        if not active or len(active) != len(eligible):
            raise ValueError("restored_active_sops_fail_original_native_validation")
        result["checks"].append({"case": "restored_original_canonical_holdout_lifecycle", "status": "PASS",
                                 "active_sops": len(active), "lifecycle": ledger.summary()})
        if command(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE]) != IMAGE:
            raise ValueError("pinned_registry_image_required")
        command(["docker", "network", "create", "--internal", "--label", "owner="+OWNER, network])
        created_network = True
        net = json.loads(command(["docker", "network", "inspect", network]))[0]
        if not net["Internal"]:
            raise ValueError("restore_network_must_be_internal")
        cid = command(["docker", "run", "-d", "--name", name, "--label", "owner="+OWNER,
            "--network", network, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", "1", "--memory", "512m", "--pids-limit", "128",
            "--user", str(os.getuid())+":"+str(os.getgid()), "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
            "-v", str(runtime)+":/scripts:ro", "-v", str(data)+":/registry:rw",
            "-v", str(configfile)+":/run/registry-config.json:ro",
            "-v", str(keyfile)+":/run/registry.token:ro", "--workdir", "/app", "--entrypoint", "node",
            IMAGE, "--import", "tsx", "/scripts/registry_server.ts"])
        observed = inspect(cid)
        if observed["Image"] != IMAGE or observed["HostConfig"]["PortBindings"]:
            raise ValueError("restored_service_runtime_identity_changed")
        identity = {"container_id": cid, "image_id": IMAGE, "network": network,
                    "target_ip": observed["NetworkSettings"]["Networks"][network]["IPAddress"]}
        deadline = time.monotonic()+20
        while True:
            if not inspect(cid)["State"]["Running"]:
                raise RuntimeError("restored_registry_service_exited")
            try:
                with socket.create_connection((identity["target_ip"], 8421), timeout=.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("restored_registry_startup_deadline")
                time.sleep(.1)
        # This qualification has no create/publish capability. The unchanged
        # production facade is reached through a read-only relay allowlist.
        relay_module.ALLOWED = {"/v3/skill/get", "/v3/skill/get-by-name", "/v3/skill/files/read"}
        relay = relay_module.RegistryRelay(identity)
        registry = TencentRegistry(instance_id=regcfg["instance_id"], service_id=regcfg["service_id"],
            bindings=[{"scope": regcfg["scope"], **regcfg["identity"]}],
            transport=HTTPTransport("http://127.0.0.1:"+str(relay.port), token, regcfg["service_id"], timeout=2))
        provider = SkillProvider({"sop": {"enabled": True, "deadline_seconds": 3}},
                                 store, ledger=ledger, registry=registry)
        readbacks = []
        for row in eligible:
            registry.verify(row["sop"], row["binding"])
            found = provider.search(regcfg["scope"], row["sop"]["name"]+" SQLite migration rollback schema verify")
            matching = [item for item, _ in found if item["skill_id"] == row["skill_id"]
                        and item["version"] == row["version"]]
            if (len(matching) != 1 or matching[0]["status"] != "ACTIVE"
                    or matching[0]["execution_authority"] is not False
                    or matching[0]["sop_hash"] != row["sop_hash"]):
                raise ValueError("restored_original_sop_context_readback_failed")
            readbacks.append({"skill_id": row["skill_id"], "version": row["version"],
                              "sop_hash": row["sop_hash"], "binding": row["binding"],
                              "holdout_successes": matching[0]["holdout_successes"],
                              "validation_receipts": matching[0]["validation_receipts"],
                              "execution_authority": False})
        result["checks"].append({"case": "actual_pinned_sdk_restored_bundle_readback", "status": "PASS",
                                 "readbacks": readbacks, "publish_attempts": 0})
        result["checks"].append({"case": "rotated_private_credential_old_credential_denied",
                                 **denied_old_credential(relay.port, old_token, regcfg, eligible[0])})
        result["checks"].append(readonly_boundary(relay.port, token, regcfg))
        result["runtime"] = {"container_id": cid, "image_sha256": IMAGE, "network_id": net["Id"],
                             "internal": True, "ports_published": False,
                             "facade_mount_files": sorted(p.name for p in runtime.iterdir())}
        result["status"] = "PASS_ACTUAL_FULL_SNAPSHOT_TENCENT_SERVICE_RESTORE"
    except Exception as exc:
        result["status"] = "FAIL_ACTUAL_TENCENT_SERVICE_RESTORE"
        result["error_type"] = type(exc).__name__
    finally:
        if relay:
            try:
                relay.close()
            except Exception as exc:
                result.update(status="FAIL_ACTUAL_TENCENT_SERVICE_RESTORE", cleanup_error_type=type(exc).__name__)
        if cid:
            try:
                observed = inspect(cid)
                if observed["Image"] != IMAGE or observed["Config"]["Labels"].get("owner") != OWNER:
                    raise RuntimeError("restore_candidate_identity_changed_before_stop")
                command(["docker", "stop", "-t", "3", cid])
                result["candidate_stopped"] = not inspect(cid)["State"]["Running"]
                if not result["candidate_stopped"]:
                    raise RuntimeError("restore_candidate_stop_not_observed")
            except Exception as exc:
                result.update(status="FAIL_ACTUAL_TENCENT_SERVICE_RESTORE", cleanup_error_type=type(exc).__name__)
        if ledger:
            ledger.close()
        if store:
            store.close()
        try:
            for component, target in local_paths.items():
                if snapshot.sql_fingerprint(target) != receipt["components"][component]["tables"]:
                    raise ValueError("readback_database_changed")
            if (snapshot.file_tree(data/"resources") != resources_before or inventory(bundle) != expected
                    or snapshot.sha(bundle/"receipt.json") != result["bundle_receipt_sha256"]
                    or snapshot.sha(runtime/"registry_server.ts") != facade_sha):
                raise ValueError("readback_inventory_changed")
        except Exception as exc:
            result.update(status="FAIL_ACTUAL_TENCENT_SERVICE_RESTORE", final_inventory_error_type=type(exc).__name__)
        if created_network:
            try:
                command(["docker", "network", "rm", network])
            except Exception as exc:
                result.update(status="FAIL_ACTUAL_TENCENT_SERVICE_RESTORE", cleanup_error_type=type(exc).__name__)
        snapshot.private_json(out/"result.json", result)
    return {"status": result["status"], "receipt": str(out/"result.json"),
            "checks": len(result["checks"]), "model_calls": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--root-go", action="store_true", required=True)
    args = parser.parse_args()
    try:
        answer = restore(args.bundle, args.output)
        print(json.dumps(answer))
        sys.exit(0 if answer["status"].startswith("PASS_") else 1)
    except Exception as exc:
        print(json.dumps({"status": "FAIL_ACTUAL_TENCENT_SERVICE_RESTORE", "error_type": type(exc).__name__}))
        sys.exit(1)
