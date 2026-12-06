"""Private recovery bundle of the actual canonical/owner/engine/budget state.

No restore is ever performed over a live database. The companion qualification
uses new isolated directories and containers. Credentials remain in this 0700
bundle; the public receipt contains hashes, counts, and identity only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

for parent in Path(__file__).resolve().parents:
    if (parent / "engmem").is_dir():
        sys.path.insert(0, str(parent))
        break
from engmem import config as C
from engmem.backup import private_snapshot, sqlite_snapshot
from engmem.coordinator import configured_epoch
from engmem.job_budget import JobLedger


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sql_fingerprint(path):
    """Complete sorted values, including BLOBs; neither values nor SQL are logged."""
    with sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        result = {}
        for name in tables:
            quoted = '"' + name.replace('"', '""') + '"'
            columns = [r[1] for r in db.execute("PRAGMA table_info(" + quoted + ")")]
            order = ",".join('"'+c.replace('"','""')+'"' for c in columns)
            digest, count = hashlib.sha256(), 0
            for row in db.execute("SELECT * FROM " + quoted + " ORDER BY " + order):
                encoded = json.dumps([{"blob_hex": x.hex()} if isinstance(x, bytes) else x for x in row],
                                     separators=(",", ":"), ensure_ascii=False).encode()
                digest.update(len(encoded).to_bytes(8,"big"));digest.update(encoded);count += 1
            result[name] = {"rows": count, "sha256": digest.hexdigest()}
        return result


def postgres_fingerprint(container, user, database):
    """Compare complete ordered rows in every application schema, without logging them."""
    def query(text):
        result = subprocess.run(['docker', 'exec', '-i', container, 'psql', '-X', '-A', '-t',
                                 '-v', 'ON_ERROR_STOP=1', '-U', user, '-d', database],
                                input=text, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=90)
        if result.returncode: raise RuntimeError('postgres_fingerprint_failed')
        if len(result.stdout) > 1_000_000: raise ValueError('postgres_fingerprint_budget')
        return result.stdout.strip()
    tables = json.loads(query("SELECT coalesce(json_agg(json_build_array(table_schema,table_name) "
        "ORDER BY table_schema,table_name),'[]'::json) FROM information_schema.tables "
        "WHERE table_type='BASE TABLE' AND table_schema NOT LIKE 'pg_%' "
        "AND table_schema <> 'information_schema';"))
    result = {}
    for schema, table in tables:
        if not re.fullmatch('[a-zA-Z0-9_]+', schema + table):
            raise ValueError('unqualified_postgres_table_identifier')
        count, digest = query(f'''SELECT count(*) || '|' || md5(coalesce(string_agg(
            row_to_json(t)::text,E'\\n' ORDER BY row_to_json(t)::text),'')) FROM "{schema}"."{table}" t;''').split('|')
        result[schema + '.' + table] = {'rows': int(count), 'md5_of_ordered_complete_rows': digest}
    return result


def ordinary_file(path):
    p = Path(path).absolute()
    if p.resolve() != p or p.is_symlink() or not p.is_file():
        raise ValueError("ordinary_owned_file_required")
    return p


def file_tree(directory, max_files=10000, max_bytes=8_000_000_000):
    directory = Path(directory).absolute()
    if directory.resolve() != directory or directory.is_symlink() or not directory.is_dir():
        raise ValueError("ordinary_owned_directory_required")
    result, total = {}, 0
    for p in sorted(directory.rglob("*")):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            raise ValueError("unqualified_recovery_tree_entry")
        if p.is_file():
            total += p.stat().st_size
            if total > max_bytes or len(result) >= max_files:
                raise ValueError("recovery_tree_budget")
            result[str(p.relative_to(directory))] = sha(p)
    return result


def private_json(path, value):
    with open(os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), "w") as f:
        json.dump(value, f, indent=2); f.flush(); os.fsync(f.fileno())

def copy_file(source,target,maximum=8_000_000_000):
    """Stream large DB/artifact bytes; the small secret copier is not suitable."""
    source=ordinary_file(source)
    if source.stat().st_size>maximum:raise ValueError('recovery_file_budget')
    before=sha(source)
    with source.open('rb') as src,open(os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as dst:
        total=0
        for block in iter(lambda:src.read(1<<20),b''):
            total+=len(block)
            if total>maximum:raise ValueError('recovery_file_budget')
            dst.write(block)
        dst.flush();os.fsync(dst.fileno())
    if before!=sha(source) or before!=sha(target):raise ValueError('recovery_file_changed')


def copy_tree(source, target):
    before = file_tree(source)
    target.mkdir(mode=0o700, parents=True)
    for name, digest in before.items():
        p = target/name; p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (Path(source)/name).open("rb") as src, open(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as dst:
            for block in iter(lambda:src.read(1<<20),b""):dst.write(block)
            dst.flush();os.fsync(dst.fileno())
        if sha(p) != digest:
            raise ValueError("recovery_tree_changed_during_copy")
    if before != file_tree(source) or before != file_tree(target):
        raise ValueError("recovery_tree_changed_during_copy")
    return {"files": len(before), "sha256": hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()}


def snapshot(config, destination):
    os.umask(0o077)
    cfg = C.load(config); epoch = configured_epoch(cfg)
    if not epoch: raise ValueError("trusted_epoch_required")
    target = Path(destination).absolute()
    if target.exists() or target.parent.resolve() != target.parent:
        raise ValueError("fresh_recovery_destination_required")
    target.mkdir(mode=0o700, parents=True)
    g = cfg["llm_gate"]
    jobs = JobLedger(g["job_ledger_path"], allowed_root=g["job_ledger_root"])
    budgets_before = jobs.summary()
    if budgets_before.get("inflight_calls") or budgets_before.get("states", {}).get("ACTIVE", 0):
        raise ValueError("logical_jobs_must_be_quiescent_for_qualified_snapshot")
    report = {"schema": "engineering-memory-full-recovery/1", "created_unix": time.time(),
              "epoch_id": epoch["epoch_id"], "epoch_receipt_sha256": epoch["receipt_sha256"],
              "production_restored": False, "components": {}, "job_budget_before": budgets_before}
    def database(name, path):
        path = ordinary_file(path); before = sql_fingerprint(path)
        sqlite_snapshot(path, target/(name+".db"))
        if before != sql_fingerprint(path) or before != sql_fingerprint(target/(name+".db")):
            raise ValueError("database_changed_during_snapshot:"+name)
        report["components"][name] = {"sha256": sha(target/(name+".db")), "tables": before}
    state = Path(cfg["state_dir"])
    database("canonical", state/"store.db")
    database("jobs", jobs.path)
    # The gate may deliberately have its own state directory. Never fall back
    # to an empty/new ledger or silently drop the actual global reservations.
    gate_db = Path(g.get("accounting_database_path", state/"llm-gate-ledger.sqlite3"))
    database("global_budget", gate_db)
    database("owner", cfg["opencode"]["db"])
    export = cfg["opencode"]["owner_export"]
    for name, path in (("owner_acp", export["acp"]["root"]), ("owner_tool_output", export["output_root"])):
        if Path(path).exists(): report["components"][name] = copy_tree(path, target/name)
        else: report["components"][name] = {"files": 0, "source_directory_absent": True}
    if cfg.get("sop", {}).get("enabled"):
        database("sop_lifecycle", cfg["sop"]["ledger_path"])
        registry_root = Path(cfg["sop"]["tencent"]["data_root"])
        database("tencent_registry", registry_root/"skills.db")
        report["components"]["tencent_resources"] = copy_tree(registry_root/"resources", target/"tencent_resources")
    private_json(target/"epoch.json", epoch)
    private_files = [("configuration.json", config), ("redaction.key", state/"redaction.key"),
                     ("owner-registry.json", cfg["opencode"]["registry"])]
    for name, value in (("bridge",cfg["bridge"]["token_file"]), ("hindsight",cfg["hindsight"]["token_file"]),
                        ("llm-gate",g["token_file"])):
        private_files.append((name+".token", Path(cfg["secrets_dir"])/value))
    if cfg.get("sop",{}).get("enabled"):
        private_files.append(("tencent.token", Path(cfg["secrets_dir"])/cfg["sop"]["tencent"]["token_file"]))
    recovery = cfg.get("full_recovery") or {}
    for name, path in recovery.get("private_files", {}).items():
        if not name or Path(name).name != name: raise ValueError("invalid_recovery_file_name")
        private_files.append((name, path))
    for name, path in private_files:
        private_snapshot(ordinary_file(path), target/name)
    for name, path in recovery.get("artifact_files", {}).items():
        if Path(name).name != name: raise ValueError("invalid_artifact_name")
        source = ordinary_file(path); item = target/"artifacts"/name
        item.parent.mkdir(mode=0o700, exist_ok=True)
        # Artifacts can exceed the small secret-file limit.
        with source.open("rb") as src, open(os.open(item,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as dst:
            for block in iter(lambda:src.read(1<<20),b""): dst.write(block)
            dst.flush(); os.fsync(dst.fileno())
        if sha(source) != sha(item): raise ValueError("artifact_changed_during_snapshot")
        report["components"]["artifact:"+name] = {"sha256":sha(item),"bytes":item.stat().st_size}
    h = cfg["hindsight"]
    observed = json.loads(subprocess.check_output(["docker","inspect",h["postgres_container"]],text=True))[0]
    expected = recovery["postgres_image_sha256"]
    if observed["Image"] != expected or not observed["State"]["Running"]:
        raise ValueError("postgres_runtime_identity_mismatch")
    pg_before = postgres_fingerprint(observed['Id'], h['postgres_user'], h['postgres_database'])
    dump = target/"hindsight.dump"
    with open(os.open(dump,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as f:
        command = subprocess.run(["docker","exec",observed["Id"],"pg_dump","-U",h["postgres_user"],"-d",h["postgres_database"],"-Fc"],
                                 stdout=f,stderr=subprocess.PIPE,timeout=120)
        f.flush();os.fsync(f.fileno())
    if command.returncode: raise RuntimeError("postgres_dump_failed")
    if pg_before != postgres_fingerprint(observed['Id'], h['postgres_user'], h['postgres_database']):
        raise ValueError('postgres_changed_during_snapshot')
    report["components"]["hindsight_postgres"] = {"container_id":observed["Id"],"image_sha256":observed["Image"],
                                                  "dump_sha256":sha(dump),"dump_bytes":dump.stat().st_size,
                                                  "row_fingerprints":pg_before}
    if jobs.summary() != budgets_before: raise ValueError("jobs_changed_during_snapshot")
    # Hash secret material privately; only count this inventory in public logs.
    private_json(target/"private-manifest.json", {"files":file_tree(target),"config_path":str(config)})
    report["status"] = "SNAPSHOT_CREATED_RESTORE_NOT_YET_PROVEN"
    private_json(target/"receipt.json", report)
    return {"status":report["status"],"bundle_path":str(target),"epoch_id":epoch["epoch_id"],
            "components":len(report["components"]),"model_calls":0}


if __name__ == "__main__":
    p = argparse.ArgumentParser();p.add_argument("--config",required=True);p.add_argument("--destination",required=True)
    a = p.parse_args()
    try: print(json.dumps(snapshot(a.config,a.destination)))
    except Exception as exc: print(json.dumps({"status":"FAIL","error_type":type(exc).__name__}));sys.exit(1)
