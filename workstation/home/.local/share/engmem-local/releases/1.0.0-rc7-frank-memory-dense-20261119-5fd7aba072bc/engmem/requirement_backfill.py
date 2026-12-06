"""One-time backfill of Core's obligation log into the requirement index (decision 2, 2026-10-19).

Capture indexes session.obligation.recorded entries as sessions advance; transitions recorded before the requirement
index existed are behind each session's capture cursor. This reads every admitted session's verified owner journal
from the start (read-only owner exports, the same reader and checks capture uses), builds exactly the records capture
would build, and reports what would change. The owner journal and Core are never written.

usage: python -m engmem.requirement_backfill --config <bank config.json> --out <report.json> [--apply]
  dry run (default): the store is opened read-only; nothing is written anywhere except the report.
  --apply: inserts the new records only (content-addressed: an identical record is a duplicate, never rewritten);
           a second run must report would_add 0.
"""
import argparse
import json
import sys
import time

from . import config as C
from .coordinator import Coordinator, configured_owner_reader
from .privacy import Redactor
from .scope import Scope
from .sources.owner import SnapshotConsumer
from .store import Store


class _Entries(SnapshotConsumer):
    """Every verified journal entry of one session from its first revision."""
    def __init__(self, sid):
        super().__init__({sid: 0})
        self.sid, self.entries = sid, []

    def entry(self, sid, entry):
        if sid == self.sid:
            self.entries.append(entry)


def run(cfg, apply=False, *, store=None, reader=None, redactor=None):
    store = store or Store(C.state_path(cfg, "store.db"), readonly=not apply)
    reader = reader or configured_owner_reader(cfg)
    coordinator = Coordinator.__new__(Coordinator)  # the record builder only: no capture loop, no writes of its own
    coordinator.cfg, coordinator.store, coordinator.reader = cfg, store, reader
    coordinator.epoch = store.trusted_epoch()
    redactor = redactor or Redactor.from_file(C.state_path(cfg, "redaction.key"))
    report = {"mode": "APPLY" if apply else "DRY_RUN_READ_ONLY", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "sessions_admitted": 0, "sessions_read": 0, "sessions_unreadable": {}, "journal_entries_scanned": 0,
              "transitions_seen": 0, "parsed": 0, "skipped_unknown": 0, "gaps": {}, "already_indexed": 0,
              "duplicate_in_journal": 0, "would_add": 0, "added": 0, "by_status": {}, "latest_by_status": {}, "records": []}
    sessions = [row for row in store.q("SELECT session_id, scope_json FROM admission WHERE state='CURRENT'")]
    report["sessions_admitted"] = len(sessions)
    latest = {}
    for sid, scope_json in sessions:
        scope = Scope(**json.loads(scope_json))
        consumer = _Entries(sid)
        try:
            reader.snapshot(sid, consumer)
        except Exception as exc:
            report["sessions_unreadable"][sid] = type(exc).__name__ + ":" + str(exc)[:120]
            continue
        report["sessions_read"] += 1
        report["journal_entries_scanned"] += len(consumer.entries)
        seen, new = set(), []
        for entry in consumer.entries:
            if entry.get("event_type") != "session.obligation.recorded":
                continue
            report["transitions_seen"] += 1
            record, why = coordinator._requirement_record(sid, scope, redactor, entry)
            if why == "owner_obligation_unrecognized":
                report["skipped_unknown"] += 1
                continue
            if why:
                report["gaps"][why] = report["gaps"].get(why, 0) + 1
                continue
            report["parsed"] += 1
            if record["evidence_id"] in seen:
                report["duplicate_in_journal"] += 1
                continue
            seen.add(record["evidence_id"])
            status = record["content"].get("status")
            report["by_status"][status] = report["by_status"].get(status, 0) + 1
            key = (sid, record["content"].get("key"))
            rank = (record["owner_proof"]["journal_revision"], record.get("event_time") or "")
            if key not in latest or rank > latest[key][0]:
                latest[key] = (rank, status)
            exists = store.get(record["evidence_id"]) is not None
            if exists:
                report["already_indexed"] += 1
            else:
                report["would_add"] += 1
                new.append(record)
            report["records"].append({"session": sid, "evidence_id": record["evidence_id"], "status": status,
                                      "key": record["content"].get("key"), "subject": record["content"].get("subject"),
                                      "journal_revision": record["owner_proof"]["journal_revision"],
                                      "entry_sha256": record["owner_proof"]["entry_sha256"],
                                      "source_hash": record["source_hash"], "action": "exists" if exists else "add"})
        if apply and new:
            with store.tx() as db:
                result = store.put_records(db, "requirement-backfill:" + sid, new)
            report["added"] += result.get("inserted", 0)
    for _, status in latest.values():
        report["latest_by_status"][status] = report["latest_by_status"].get(status, 0) + 1
    report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return report


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    report = run(C.load(args.config), apply=args.apply)
    with open(args.out, "w") as stream:
        json.dump(report, stream, indent=1)
    print(json.dumps({k: v for k, v in report.items() if k != "records"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
