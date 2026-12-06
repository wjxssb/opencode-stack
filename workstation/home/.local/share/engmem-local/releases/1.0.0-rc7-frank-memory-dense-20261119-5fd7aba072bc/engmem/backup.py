"""Daily backup: Hindsight Postgres (pg_dump custom format) + canonical store (SQLite online backup).

Restore procedure (documented in FINAL_PRODUCTION_REPORT.md):
  store : stop capture/deliver/bridge; copy backups/store-<ts>.db to store.db; start.
  pg    : docker exec -i engmem-hindsight-pg pg_restore -U engmem -d engmem --clean < pg-<ts>.dump
Rebuilding requires an explicit qualified privacy namespace and reconciliation;
never replay old privacy-policy data automatically. Preserve the gate budget
SQLite snapshot across rollback so reserved/unknown model calls are not refunded.
"""
import json
import hashlib
import importlib.util
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config as C

KEEP = 14


def _prune(directory, prefix):
    files = sorted(Path(directory).glob(prefix + "*"))
    for old in files[:-KEEP]:
        old.unlink()


def sqlite_snapshot(source, destination):
    """Backup the committed DB plus WAL through SQLite, with private output from byte zero."""
    source, destination = Path(source), Path(destination)
    if source.is_symlink() or not source.is_file():
        raise ValueError("existing_owned_database_required")
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    src = dst = None
    try:
        src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        dst = sqlite3.connect(destination)
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("backup_integrity_failed")
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        if dst is not None: dst.close()
        if src is not None: src.close()
    with destination.open("rb") as f:
        os.fsync(f.fileno())
    return {"path": str(destination), "bytes": destination.stat().st_size}


def private_snapshot(source,destination):
    """Recovery key/config stays private; reports expose only its hash."""
    source,destination=Path(source),Path(destination)
    if source.is_symlink() or not source.is_file():raise ValueError('ordinary_recovery_file_required')
    with source.open('rb') as src, open(os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as dst:
        body=src.read(8*1024*1024+1)
        if len(body)>8*1024*1024:raise ValueError('recovery_file_budget')
        dst.write(body);dst.flush();os.fsync(dst.fileno())
    return {'path':str(destination),'bytes':len(body),'sha256':hashlib.sha256(body).hexdigest()}


def full_backup(cfg):
    """The trusted deployment uses the same complete bundle as its restore drill."""
    tool = Path(__file__).resolve().parents[1] / 'production/tools/full_snapshot.py'
    if tool.is_symlink() or not tool.is_file():
        raise ValueError('qualified_full_snapshot_tool_required')
    spec = importlib.util.spec_from_file_location('engineering_memory_full_snapshot', tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ts = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    destination = C.state_path(cfg, 'backups', 'full-' + ts)
    result = module.snapshot(cfg['_path'], destination)
    status = C.state_path(cfg, 'status', 'backup.json')
    payload = {'updated_at': time.time(), **result, 'restore_status': 'NOT_TESTED_FOR_THIS_BUNDLE'}
    with open(os.open(status, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as out:
        json.dump(payload, out); out.flush(); os.fsync(out.fileno())
    return payload


def main():
    cfg = C.load()
    if cfg.get('trusted_memory_epoch'):
        print(json.dumps(full_backup(cfg)))
        return
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    result = {"at": ts}
    sdir = C.state_path(cfg, "backups", "x").parent
    result["store"] = sqlite_snapshot(C.state_path(cfg, "store.db"), sdir / f"store-{ts}.db")
    gate_db = C.state_path(cfg, "llm-gate-ledger.sqlite3")
    if gate_db.exists():
        result["gate_budget"] = sqlite_snapshot(gate_db, sdir / f"gate-budget-{ts}.db")
        _prune(sdir, "gate-budget-")
    else:
        result["gate_budget"] = {"status": "legacy_json_accounting_only"}
    if cfg.get('trusted_memory_epoch'):
        job_db=Path(cfg['llm_gate']['job_ledger_path'])
        result['job_budget']=sqlite_snapshot(job_db,sdir/f'job-budget-{ts}.db')
        _prune(sdir,'job-budget-')
        from .coordinator import configured_epoch
        receipt=configured_epoch(cfg)
        ep_path=sdir/f'epoch-{ts}.json'
        with open(os.open(ep_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as out:
            json.dump(receipt,out,sort_keys=True);out.flush();os.fsync(out.fileno())
        result['epoch']={'path':str(ep_path),'epoch_id':receipt['epoch_id'],'receipt_sha256':receipt['receipt_sha256']}
        _prune(sdir,'epoch-')
        result['redaction_key']=private_snapshot(C.state_path(cfg,'redaction.key'),sdir/f'redaction-key-{ts}.key')
        result['configuration']=private_snapshot(cfg['_path'],sdir/f'config-{ts}.json')
        if cfg.get('sop',{}).get('enabled'):
            result['sop_lifecycle']=sqlite_snapshot(cfg['sop']['ledger_path'],sdir/f'sop-ledger-{ts}.db')
            _prune(sdir,'sop-ledger-')
        for prefix in ('redaction-key-','config-'):_prune(sdir,prefix)
    _prune(sdir, "store-")
    pdir = sdir
    pg_path = pdir / f"pg-{ts}.dump"
    with open(os.open(pg_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        r = subprocess.run(["docker", "exec", cfg['hindsight'].get('postgres_container','engmem-hindsight-pg'), "pg_dump", "-U",
                           cfg['hindsight'].get('postgres_user','engmem'), "-Fc", cfg['hindsight'].get('postgres_database','engmem')],
                           stdout=out, stderr=subprocess.PIPE, timeout=1800)
    result["pg"] = {"path": str(pg_path), "bytes": pg_path.stat().st_size, "rc": r.returncode,
                    "error": 'pg_dump_failed' if r.returncode else None}
    if r.returncode != 0:
        pg_path.unlink(missing_ok=True)
    _prune(pdir, "pg-")
    status = C.state_path(cfg, "status", "backup.json")
    status.write_text(json.dumps({"updated_at": time.time(), **result}))
    print(json.dumps(result))
    if r.returncode != 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
