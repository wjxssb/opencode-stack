"""Read-only reconciliation report for quarantined deliveries (memory audit 2026-10-18 Phase 8).

usage: python -m engmem.reconcile_dryrun --config <bank config.json> [--out report.json]

For each quarantined delivery it asks Hindsight's supported API (never its PostgreSQL tables): the document by its
document_id (content and payload_hash), and the operation of every attempt the delivery may have dispatched. It
classifies, and recommends, without changing anything:
  CONFIRMED_COMMITTED  the document holds exactly this revision          -> recommend ACK
  CONFIRMED_SUPERSEDED a later revision of the document was delivered   -> recommend ACK as superseded
  CONFIRMED_ABSENT     no document, every attempt's operation unknown to Hindsight or failed/cancelled -> recommend PENDING
                       only while the episode is still current at this revision; a deleted or revised episode is
                       SUPERSEDE (never replay: a retry would resurrect deleted or outdated content)
  CONFIRMED_DELETED_AFTER_COMMIT  an attempt completed and a later acked delete removed the document -> ACK
  PARTIAL_OR_CONFLICT  the document holds other content, no acked successor -> HOLD (manual audit)
  UNKNOWN              an operation still runs, or a read failed           -> HOLD
Only GET requests are sent; the store is opened read-only.
"""
import argparse
import json
import sys
import time
import uuid
from urllib.parse import quote

from . import config as C
from .deliver import Deliverer, Hindsight, bank_path, jdump
from .store import Store


def classify(deliverer, d, acked_payloads, deletes):
    bank, _op, body = deliverer._item(d, check_admission=False)
    expected = body["items"][0]["content"]
    ops = []
    for attempt in range(1, max(1, d.get("attempts") or 1) + 1):
        key = [deliverer.h["engine_commit"], bank, d["document_id"], d["payload_hash"]]
        if attempt > 1:
            key.append(attempt)
        op = str(uuid.uuid5(uuid.NAMESPACE_URL, jdump(key)))
        status, value = deliverer.hs.request("GET", bank_path(bank, "/operations/" + op), allow=(200, 404))
        ops.append({"attempt": attempt, "operation_id": op, "status": (value or {}).get("status") if status == 200 else "not_found"})
    status, doc = deliverer.hs.request("GET", bank_path(bank, "/documents/" + quote(d["document_id"], safe="")), allow=(200, 404))
    stored = None
    if status == 200 and doc:
        meta = doc.get("document_metadata") or {}
        stored = {"payload_hash": meta.get("payload_hash"), "matches_text": doc.get("original_text") == expected,
                  "memory_unit_count": doc.get("memory_unit_count")}
    running = [o for o in ops if o["status"] in ("pending", "processing", "running", "queued")]
    episode = deliverer.store.episode(d["document_id"].split(":")[0])
    current = bool(episode and episode["status"] != "deleted" and episode["revision"] == d["body"]["metadata"].get("revision"))
    deleted_after = any(at > d["updated_at"] - 86400 * 365 for at in deletes.get(d["document_id"], []))
    if running:
        verdict, action = "UNKNOWN", "HOLD: an operation is still running"
    elif stored and stored["payload_hash"] == d["payload_hash"] and stored["matches_text"]:
        verdict, action = "CONFIRMED_COMMITTED", "ACK (readback matches this revision)"
    elif stored and stored["payload_hash"] in acked_payloads.get(d["document_id"], set()):
        verdict, action = "CONFIRMED_SUPERSEDED", "ACK as superseded (a later acked revision holds the document)"
    elif stored is None and any(o["status"] == "completed" for o in ops) and deleted_after:
        verdict, action = "CONFIRMED_DELETED_AFTER_COMMIT", "ACK (the retain completed; a later acked delete removed it; never replay)"
    elif stored is None and all(o["status"] in ("not_found", "failed", "cancelled") for o in ops):
        verdict = "CONFIRMED_ABSENT"
        action = ("PENDING (nothing was stored; the episode is current at this revision: a bounded retry may deliver it)" if current
                  else "SUPERSEDE (nothing was stored, but the episode is deleted or revised: never replay this revision)")
    elif stored is not None:
        verdict, action = "PARTIAL_OR_CONFLICT", "HOLD: the document holds other content and no acked revision explains it"
    else:
        verdict, action = "UNKNOWN", "HOLD: operation outcomes do not settle the delivery"
    return {"delivery_id": d["delivery_id"], "document_id": d["document_id"], "payload_hash": d["payload_hash"],
            "attempts": d.get("attempts"), "last_error": d.get("last_error"), "bank": bank, "operations": ops,
            "stored": stored, "episode": None if not episode else {"status": episode["status"], "current_revision": episode["revision"] == d["body"]["metadata"].get("revision")},
            "verdict": verdict, "recommendation": action}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    cfg = C.load(args.config)
    store = Store(C.state_path(cfg, "store.db"), readonly=True)
    deliverer = object.__new__(Deliverer)  # no jobs, owner link or worker: only the item and readback logic
    deliverer.cfg, deliverer.store, deliverer.h, deliverer.d = cfg, store, cfg["hindsight"], cfg["delivery"]
    deliverer.hs = Hindsight(cfg["hindsight"]["url"], C.secret(cfg, cfg["hindsight"]["token_file"]), timeout=10)
    deliverer.epoch = store.trusted_epoch()
    acked, deletes = {}, {}
    for row in store.q("SELECT document_id,payload_hash,action,updated_at FROM deliveries WHERE state='acked'"):
        if row[2] == "delete":
            deletes.setdefault(row[0], []).append(row[3])
        else:
            acked.setdefault(row[0], set()).add(row[1])
    report = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "mode": "DRY_RUN_READ_ONLY", "deliveries": []}
    for row in store.q("SELECT * FROM deliveries WHERE state='quarantined' ORDER BY updated_at"):
        d = dict(row)
        d["body"] = json.loads(d["body_json"])
        try:
            report["deliveries"].append(classify(deliverer, d, acked, deletes))
        except Exception as exc:
            report["deliveries"].append({"delivery_id": d["delivery_id"], "verdict": "UNKNOWN",
                                         "recommendation": "HOLD: " + type(exc).__name__, "error": str(exc)[:200]})
    counts = {}
    for item in report["deliveries"]:
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
    report["summary"] = counts
    text = json.dumps(report, indent=1)
    if args.out:
        with open(args.out, "w") as stream:
            stream.write(text + "\n")
    print(json.dumps({"summary": counts, "total": len(report["deliveries"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
