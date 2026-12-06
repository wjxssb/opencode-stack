"""One-time settling of retains stuck in quarantine or dead letter (2026-11-05: 116 rows).

Most were quarantined by timed-out thinking calls and refused connections, then out of attempts: reconcile_quarantined only
retries below max_attempts, so nothing would ever look at them again. Each row is judged from the job ledger and the engine's
own operation records, one attempt at a time:

  redrive        current revision of an admitted episode, and nothing can have been stored unseen: every attempt's job settled
                 failed, or its engine operation failed or was cancelled and the longest call window has passed since.
  retire         its episode is gone or moved to another revision, or another row of this revision was acknowledged. It can
                 only ever fail its reconciliation: it leaves the outbox, recorded as a reconciliation.
  hold           anything else (an operation that completed or is still running, a job not settled, an engine that cannot say).
  enqueue        not a stuck row: a current episode whose revision has no live or acknowledged delivery at all.

usage: engmem --config <bank config.json> delivery-redrive --out <report.json> [--apply]
  dry run (default): the store is opened read-only; the engine's operations are read; nothing is written but the report.
  --apply: acts on each row in its own transaction; a second run finds nothing to redrive.
Run it after the release whose retains succeed: a redriven row gets one more attempt, and a failure quarantines it again.
"""
import json
import time

from . import config as C
from .deliver import Deliverer, bank_id, bank_path, operation_id
from .job_budget import JobLedger
from .store import Store

CALL_WINDOW_SECONDS = 900.0
_LIVE = ("acked", "pending", "retry", "inflight")


def judge(store, jobs, operation, d, epoch, h, now, *, window=CALL_WINDOW_SECONDS):
    """(action, why, attempts to release) for one stuck row. ``operation``: (bank, delivery, attempt) -> engine status or None."""
    meta = d["body"].get("metadata") or {}
    ep = store.episode(meta.get("episode_id") or d["document_id"].split(":")[0])
    if not ep or ep["status"] == "deleted":
        return "retire", "episode_gone", []
    if ep["revision"] != meta.get("revision"):
        return "retire", "newer_revision", []
    admission = store.admission(ep["session_id"])
    if not admission or admission["state"] != "CURRENT" or admission.get("trust_epoch_id") != epoch["epoch_id"]:
        return "hold", "session_not_current", []
    if meta.get("trust_epoch_id") != epoch["epoch_id"] or ep.get("trust_epoch_id") != epoch["epoch_id"]:
        return "retire", "another_epoch", []
    rows = store.q("SELECT body_json FROM deliveries WHERE document_id=? AND lane=? AND action='retain' AND state='acked' AND delivery_id<>?",
                   (d["document_id"], d["lane"], d["delivery_id"]))
    if any((json.loads(row[0]).get("metadata") or {}).get("revision") == meta.get("revision") for row in rows):
        return "retire", "acknowledged_elsewhere", []
    bank = bank_id(h["service_instance_id"], meta["scope"], d["lane"], h["privacy_epoch"], trust_epoch_id=epoch["epoch_id"])
    release = []
    for attempt in range(1, max(d.get("attempts") or 0, 1) + 1):
        try:
            job = jobs.get(Deliverer._job_id(bank, d["delivery_id"], attempt))
        except ValueError:
            job = None
        status = operation(bank, d, attempt)
        if status not in (None, "failed", "cancelled"):
            return "hold", "operation_" + str(status), []
        if job is None:
            continue
        calls = job.get("call_records") or []
        if job["status"] in ("FAILED", "CANCELLED", "BUDGET_EXHAUSTED") and all(c.get("status") == "SETTLED" for c in calls):
            continue
        if job["status"] not in ("AMBIGUOUS", "FAILED", "CANCELLED", "BUDGET_EXHAUSTED"):
            return "hold", "job_" + str(job["status"]).lower(), []
        if status is None:
            return "hold", "unknown_call_without_an_operation", []
        if now - float(job["updated"]) < window:
            return "hold", "call_window_open", []
        release.append(attempt)
    return "redrive", d["state"], release


def _stranded(store, epoch):
    """Current deliverable episodes of admitted sessions whose revision no live or acknowledged delivery carries."""
    out = []
    for eid, revision, doc in store.q("SELECT e.episode_id, e.revision, e.doc_json FROM episodes e JOIN admission a ON a.session_id=e.session_id "
                                      "WHERE e.status='current' AND a.state='CURRENT' AND a.trust_epoch_id=?", (epoch["epoch_id"],)):
        doc = json.loads(doc)
        if not (doc.get("user_count") or doc.get("tool_count")):
            continue
        rows = store.q("SELECT state, body_json FROM deliveries WHERE document_id=? AND lane='episodes' AND action='retain' "
                       "AND json_extract(body_json,'$.metadata.revision')=?", (eid, revision))
        if any(row[0] in (*_LIVE, "quarantined", "deadletter") for row in rows):
            continue
        out.append((eid, revision, json.loads(rows[-1][1]) if rows else None))
    return out


def run(cfg, apply=False, *, store=None, jobs=None, hs=None, now=None, window=CALL_WINDOW_SECONDS):
    own = store is None
    store = store or Store(C.state_path(cfg, "store.db"), readonly=not apply)
    try:
        epoch = store.trusted_epoch()
        if not epoch:
            raise ValueError("trusted_epoch_required")
        gate = cfg["llm_gate"]
        jobs = jobs or JobLedger(gate["job_ledger_path"], allowed_root=gate["job_ledger_root"])
        if hs is None:
            from .deliver import Hindsight
            hs = Hindsight(cfg["hindsight"]["url"], C.secret(cfg, cfg["hindsight"]["token_file"]))
        now = now if now is not None else time.time()

        def operation(bank, d, attempt):
            op = operation_id(cfg["hindsight"], bank, d, attempt)
            _, body = hs.request("GET", bank_path(bank, "/operations/" + op), allow=(200, 404))
            return (body or {}).get("status")

        report = {"mode": "APPLY" if apply else "DRY_RUN_READ_ONLY", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "rows": 0, "redrive": 0, "retire": 0, "hold": 0, "enqueue": 0, "done": 0, "why": {}, "items": []}
        rows = store.q("SELECT * FROM deliveries WHERE action='retain' AND state IN ('quarantined','deadletter') ORDER BY updated_at")
        for row in rows:
            d = dict(row)
            d["body"] = json.loads(d["body_json"])
            report["rows"] += 1
            try:
                action, why, release = judge(store, jobs, operation, d, epoch, cfg["hindsight"], now, window=window)
            except Exception as exc:
                action, why, release = "hold", "unreadable:" + type(exc).__name__, []
            report[action] += 1
            key = action + ":" + why
            report["why"][key] = report["why"].get(key, 0) + 1
            report["items"].append({"delivery": d["delivery_id"], "action": action, "why": why, "release": release, "attempts": d.get("attempts")})
            if not apply or action == "hold":
                continue
            if action == "redrive":
                store.release_and_redrive(d["delivery_id"], release, note="delivery-redrive")
            else:
                store.retire_delivery(d["delivery_id"], why)
            report["done"] += 1
        for eid, revision, body in _stranded(store, epoch):
            report["enqueue"] += 1
            report["items"].append({"document": eid, "action": "enqueue", "why": "no_body" if body is None else "no_live_delivery"})
            if apply and body is not None:
                body.pop("redelivery", None)
                with store.tx() as db:
                    store.enqueue(db, "episodes", "retain", eid, body)
                report["done"] += 1
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return report
    finally:
        if own:
            store.close()


def write_report(cfg, out, *, apply=False):
    report = run(cfg, apply=apply)
    with open(out, "w") as stream:
        json.dump(report, stream, indent=1)
    print(json.dumps({k: v for k, v in report.items() if k != "items"}, indent=1))
