"""Read-only exporters for owner journals kept in SQLite by other components.

* Supervisor: durable job/attempt records in OpenCode plugin storage
  (``kv`` keys ``plugin:<id>:<id>/v1/jobs/<jobID>``).
* CWK protected ledger: an allowlist of task / wait / deadlock / canonical
  attempt events. Coordination telemetry (actor.phase/observed/health…) is
  deliberately not exported.
* ACP: hash-verified ``state.json`` envelopes; each compression block names the
  exact original message IDs it replaced.

All database access is ``mode=ro`` + ``PRAGMA query_only`` with short
transactions; no file is written and no owner process is contacted.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

from ..canonical import iso_millis
from .integrity import object_fields

CWK_EVENT_TYPES = ("task.created", "task.assigned", "task.claimed", "task.completed", "task.status",
                   "wait.resolved", "deadlock.detected", "canonical.attempt.observed", "canonical.attempt.reserved",
                   "canonical.attempt.output_admitted", "canonical.ownership.settled", "canonical.criterion.verified",
                   "canonical.dispatch.requested", "canonical.execution.bound", "canonical.evidence.admitted")


def ro_connect(path):
    db = sqlite3.connect(f"file:{Path(path).expanduser()}?mode=ro", uri=True, timeout=2)
    db.execute("PRAGMA query_only=1")
    db.execute("PRAGMA busy_timeout=2000")
    return db


def digest(v):
    return hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


# ------------------------------------------------------------------ Supervisor
def supervisor_jobs(opencode_db):
    db = ro_connect(opencode_db)
    try:
        rows = db.execute("SELECT key, value, time_updated FROM kv WHERE key LIKE 'plugin:%/v1/jobs/%'").fetchall()
    finally:
        db.close()
    out = []
    for key, value, updated in rows:
        try:
            out.append((key, json.loads(value), updated))
        except ValueError:
            continue
    return out


def expand_supervisor_job(key, job, *, recorded_at):
    """One record per attempt revision; session linkage from the job's owner."""
    records = []
    owner = job.get("owner") or {}
    call = job.get("sourceCall") or {}
    session = owner.get("sessionID") or call.get("sessionID")
    if not session:
        return records, [{"code": "supervisor_job_without_session", "key_hash": digest(key)}]
    for attempt in job.get("attempts") or []:
        facts = attempt.get("facts") or {}
        proc = facts.get("process") or {}
        state = attempt.get("state")
        ec = facts.get("exitCode")
        content = {"jobID": job.get("jobID"), "attemptID": attempt.get("attemptID"), "state": state, "exitCode": ec,
                   "template": job.get("template"), "signal": facts.get("signal"),
                   "termination": facts.get("terminationConfirmation"), "pid": proc.get("pid"),
                   "terminal": (attempt.get("terminalEvent") or {}).get("deliveryState"),
                   "revision": job.get("revision")}
        rec = {"canonical_session_id": session, "source_record_id": f"supervisor:{job.get('jobID')}:{attempt.get('attemptID')}",
               "event_type": "supervisor_receipt", "event_time": iso_millis(attempt.get("updatedAt") or attempt.get("startedAt") or job.get("updatedAt")),
               "recorded_at": recorded_at, "content": content, "tool_name": "supervisor_job",
               "tool_call_id": call.get("callID") or job.get("jobID"), "message_id": call.get("messageID"),
               "tool_status": {"completed": "completed", "failed": "failed", "unknown": "unknown", "cancelled": "cancelled",
                               "killed": "cancelled", "timed_out": "timeout"}.get(state, state),
               "exit_code": ec if isinstance(ec, int) and not isinstance(ec, bool) else None,
               "outcome_attested": state == "completed" and isinstance(ec, int),
               "execution_identity": {"job": job.get("jobID"), "attempt": attempt.get("attemptID"), "pid": proc.get("pid"),
                                      "start_ticks": proc.get("startTicks") or proc.get("start_ticks")}}
        rec["source_hash"] = digest(attempt)
        rec["source_revision"] = digest([key, attempt, job.get("revision")])
        records.append(rec)
    return records, []


# -------------------------------------------------------------------------- CWK
def cwk_events(ledger, after_seq, limit=2000, floor_ms=None):
    db = ro_connect(ledger)
    try:
        if not after_seq and floor_ms:
            first = db.execute("SELECT min(seq) FROM events WHERE at>=?", (floor_ms,)).fetchone()[0]
            after_seq = (first or 1) - 1
        q = ",".join("?" * len(CWK_EVENT_TYPES))
        return db.execute(f"SELECT seq, at, type, data FROM events WHERE seq>? AND type IN ({q}) ORDER BY seq LIMIT ?",
                          (after_seq, *CWK_EVENT_TYPES, limit)).fetchall(), \
            db.execute("SELECT max(seq) FROM events").fetchone()[0]
    finally:
        db.close()


def expand_cwk_event(seq, at, etype, data, *, recorded_at):
    try:
        d = json.loads(data)
    except ValueError:
        return None
    status = d.get("status") or {"task.completed": "completed", "wait.resolved": d.get("outcome") or d.get("state"),
                                 "deadlock.detected": "deadlock"}.get(etype) or etype.rsplit(".", 1)[-1]
    session = d.get("sessionID") or d.get("session") or f"cwk-ledger"
    rec = {"canonical_session_id": session, "source_record_id": f"cwk:{seq}", "event_type": "cwk_receipt",
           "event_time": iso_millis(at), "recorded_at": recorded_at, "source_sequence": seq,
           "content": {"type": etype, **{k: v for k, v in d.items() if k != "type"}},
           "tool_name": etype, "tool_call_id": str(d.get("task") or d.get("wait") or d.get("attempt") or seq),
           "tool_status": {"CANCELLED": "cancelled", "TIMEOUT": "timeout", "DONE": "completed", "FAILED": "failed"}.get(str(status).upper(), str(status).lower()),
           "task_id": d.get("task")}
    rec["source_hash"] = digest([seq, data])
    rec["source_revision"] = rec["source_hash"]
    return rec


# -------------------------------------------------------------------------- ACP
def acp_states(acp_root):
    root = Path(acp_root).expanduser()
    for scope in ("main", "review", "subagent"):
        base = root / scope
        if not base.is_dir():
            continue
        for entry in os.scandir(base):
            f = Path(entry.path) / "state.json"
            try:
                st = f.stat()
            except OSError:
                continue
            yield scope, entry.name, f, st.st_mtime_ns


def read_acp_state(path, max_bytes=64_000_000):
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("acp_state_too_large")
    env, fields = object_fields(raw.decode('utf-8'))
    state = env.get("state") or {}
    state_raw = next((value for key, _, value in fields if key == 'state'), '')
    if (hashlib.sha256(state_raw.encode()).hexdigest() != env.get('hash') or state.get('schema') != 2
            or state.get('kernel') != 'b30723f294bb5902dfff9930d21d1f03b26de176'
            or state.get('identity') != Path(path).parent.name
            or not isinstance(state.get('revision'), int) or isinstance(state.get('revision'), bool)):
        raise ValueError('acp_state_integrity_mismatch')
    if not isinstance(state.get("compression", {}).get("blocks"), list):
        raise ValueError("acp_state_shape")
    return env, state


def expand_acp_blocks(scope, identity, env, state, session_of, *, recorded_at):
    """session_of(message_id) -> session id (from captured evidence) or None."""
    records, gaps = [], []
    for block in state["compression"]["blocks"]:
        ids = block.get("effectiveMessageIds") or []
        if isinstance(ids, str):
            try:
                ids = json.loads(ids.replace("'", '"'))
            except ValueError:
                ids = []
        msg_ids = sorted({i.split(":", 1)[0] for i in ids if isinstance(i, str)})
        sessions = {session_of(m) for m in msg_ids} - {None}
        unresolved = [m for m in msg_ids if session_of(m) is None]
        if unresolved:
            gaps.append({'code': 'acp_block_originals_unresolved', 'identity': identity,
                         'block': block.get('blockId'), 'unresolved_count': len(unresolved)})
            continue
        if not sessions:
            continue  # block belongs to a session outside the capture scope/window
        if len(sessions) != 1:
            gaps.append({"code": "acp_block_session_unresolved", "identity": identity, "block": block.get("blockId"),
                         "candidates": len(sessions)})
            continue
        session = sessions.pop()
        content = {"summary": block.get("summary") or "", "blockId": block.get("blockId"), "scope": scope,
                   "active": block.get("active"), "tier": block.get("tier"), "generation": block.get("generation"),
                   "compressedTokens": block.get("compressedTokens"), "startRef": block.get("startRef"), "endRef": block.get("endRef")}
        rec = {"canonical_session_id": session, "source_record_id": f"acp:{scope}:{identity}:{block.get('blockId')}",
               "event_type": "acp_block", "event_time": iso_millis(block.get("createdAt")), "recorded_at": recorded_at,
               "content": content["summary"], "status": "active" if block.get("active") else "archived", "synthetic": True,
               "derived_from_refs": [f"opencode:{session}:{m}" for m in msg_ids],
               "lineage_status": "declared",
               "lineage": {"kind": "acp_block", "scope": scope, "identity": identity, "block": block.get("blockId"),
                           "compressCallId": block.get("compressCallId"), "message_ids": msg_ids,
                           "directBlockIds": block.get("directBlockIds"), "state_hash": env.get("hash"),
                           "revision": state.get("revision")}}
        rec["source_hash"] = digest(block)
        rec["source_revision"] = digest([identity, block])
        records.append(rec)
    return records, gaps
