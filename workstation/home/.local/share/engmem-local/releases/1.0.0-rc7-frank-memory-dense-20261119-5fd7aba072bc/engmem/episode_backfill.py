"""One-time return of episodes a transient GAP withdrew (2026-11-05).

_withdraw deletes a session's episodes when its scope cannot be established. The session was admitted again later, but
an unchanged revision returned early from upsert_episode and the retain's payload was already in the outbox, so those
episodes stayed invisible with their evidence intact. Store.upsert_episode brings one back when capture next replays
its session; a session that stays idle is never replayed, which is what this is for.

Only deleted episodes of sessions whose stored admission is CURRENT in this trust epoch are touched, each composed from
the session's live records exactly as capture composes it. A tombstoned episode stays deleted, a turn that no longer
composes is reported and left, and the session's current episodes are not looked at. Delivery still fetches a fresh
owner admission before it spends anything. No owner, engine or model is contacted here.

usage: engmem --config <bank config.json> episode-backfill --out <report.json> [--apply]
  dry run (default): the store is opened read-only; nothing is written anywhere except the report.
  --apply: revives and enqueues in one transaction per session; a second run must report would_revive 0.
"""
import json
import time

from . import config as C
from .coordinator import Coordinator
from .scope import Scope
from .store import Store


def run(cfg, apply=False, *, store=None):
    own = store is None
    store = store or Store(C.state_path(cfg, "store.db"), readonly=not apply)
    try:
        epoch = store.trusted_epoch()
        if not epoch:
            raise ValueError("trusted_epoch_required")
        coordinator = Coordinator.__new__(Coordinator)  # the composer only: no capture loop, no owner reader
        coordinator.cfg, coordinator.store, coordinator.epoch = cfg, store, epoch
        report = {"mode": "APPLY" if apply else "DRY_RUN_READ_ONLY", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "sessions": 0, "deleted_episodes": 0, "would_revive": 0, "would_redeliver": 0, "would_restore": 0,
                  "new_revision": 0, "revived": 0, "redelivered": 0, "kept_deleted": 0, "not_recomposed": 0,
                  "session_missing": 0, "sessions_failed": {}, "episodes": []}
        rows = store.q("SELECT e.session_id, a.scope_json, e.episode_id, e.revision, e.doc_json FROM episodes e "
                       "JOIN admission a ON a.session_id=e.session_id "
                       "WHERE e.status='deleted' AND a.state='CURRENT' AND a.trust_epoch_id=? ORDER BY e.session_id, e.event_time",
                       (epoch["epoch_id"],))
        sessions = {}
        for row in rows:
            sessions.setdefault(row[0], {"scope": row[1], "deleted": {}})["deleted"][row[2]] = (row[3], json.loads(row[4]))
        report["sessions"] = len(sessions)
        report["deleted_episodes"] = len(rows)
        for sid, entry in sessions.items():
            try:
                _session(report, store, coordinator, sid, entry, apply)
            except Exception as exc:
                report["sessions_failed"][sid] = type(exc).__name__ + ":" + str(exc)[:120]
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return report
    finally:
        if own:
            store.close()


def _session(report, store, coordinator, sid, entry, apply):
    session = store.session(sid)
    deleted = entry["deleted"]
    if not session:
        report["session_missing"] += len(deleted)
        return
    # The body names the project by its label, which the admission row does not keep: the episode's own.
    label = next(iter(deleted.values()))[1].get("scope_label") or ""
    scope = Scope(**json.loads(entry["scope"]), project_label=label)
    plans = []
    for ep in coordinator._composed(sid, scope, session["info"]):
        if ep["episode_id"] not in deleted:
            continue
        revision = deleted[ep["episode_id"]][0]
        action = "redeliver" if ep["revision"] != revision else store.revival(ep)
        if action is None:
            report["kept_deleted"] += 1
            deleted.pop(ep["episode_id"])
            continue
        if ep["revision"] != revision:
            report["new_revision"] += 1
        plans.append((ep, action))
        deleted.pop(ep["episode_id"])
    report["not_recomposed"] += len(deleted)
    for ep, action in plans:
        report["would_revive"] += 1
        report["would_redeliver" if action == "redeliver" and ep["deliverable"] else "would_restore"] += 1
        report["episodes"].append({"episode_id": ep["episode_id"], "session": sid, "action": action})
    if not apply or not plans:
        return
    with store.tx() as db:
        # Admission may have changed since the read above; only a session still current is revived.
        admission = store.admission(sid)
        if not admission or admission["state"] != "CURRENT" or admission.get("trust_epoch_id") != coordinator.epoch["epoch_id"]:
            return
        for ep, action in plans:
            sent = coordinator._commit_episode(db, sid, scope, ep)
            report["revived"] += 1
            report["redelivered"] += 1 if sent else 0


def write_report(cfg, out, *, apply=False):
    report = run(cfg, apply=apply)
    with open(out, "w") as stream:
        json.dump(report, stream, indent=1)
    print(json.dumps({k: v for k, v in report.items() if k != "episodes"}, indent=1))
