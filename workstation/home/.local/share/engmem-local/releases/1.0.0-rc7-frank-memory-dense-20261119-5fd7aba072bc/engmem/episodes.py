"""Deterministic episode composition from canonical evidence.

An episode is one closed turn (user prompt(s) -> tools -> idle marker). The
episode digest is a *derived* document built mechanically from canonical
records -- no LLM summary is involved -- and every line carries the short ID
and authority of the record it came from. Two lanes:

  episodes : USER_DECLARED / TOOL_REPORTED / OWNER_REPORTED / TRACE / state lines
  claims   : the turn's final assistant narration, labelled CLAIM_ONLY

Episodes add zero corroboration: they are navigation over existing evidence.
"""
from __future__ import annotations

import hashlib
import json

from .store import digest, scope_key

EPISODE_DOC_CHARS = 24000
CLAIM_DOC_CHARS = 3000
USER_CHARS = 1500
ARG_CHARS = 240
FAIL_OUT_CHARS = 4000
OK_OUT_CHARS = 2400
QUIET_CLOSE_SECONDS = 2 * 3600  # a turn with no idle marker and no activity for 2h closes as "incomplete"


def short(eid):
    return eid[3:15] if eid.startswith("ev_") else eid[:12]


def _one_line(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _args(r):
    a = r.get("tool_arguments") or {}
    if isinstance(a, dict):
        for k in ("command", "filePath", "path", "pattern", "url", "query", "description"):
            if a.get(k):
                return _one_line(a[k], ARG_CHARS)
    return _one_line(a, ARG_CHARS)


def turns(records):
    """Split a session's records into turns closed by idle markers."""
    ordered = sorted(records, key=lambda r: (r.get("event_time") or "", r["source_record_id"]))
    current, out = [], []
    for r in ordered:
        if r.get("fork_copy_of"):
            continue
        current.append(r)
        c = r.get("content")
        if r["event_type"] == "projected_transition" and isinstance(c, dict) and c.get("type") == "idle":
            out.append({"records": current, "closing": r, "outcome": c.get("outcome")})
            current = []
    return out, current


def closed_turns(ordered):
    """The turns of records already in turns()'s order, each as soon as its idle marker comes, so that one turn at a time is held."""
    current = []
    for r in ordered:
        if r.get("fork_copy_of"):
            continue
        current.append(r)
        c = r.get("content")
        if r["event_type"] == "projected_transition" and isinstance(c, dict) and c.get("type") == "idle":
            yield {"records": current, "closing": r, "outcome": c.get("outcome")}
            current = []


def compose(session_info, scope_label, turn):
    recs = turn["records"]
    closing = turn["closing"]
    session_id = closing["canonical_session_id"]
    lines, members, tool_lines, extra = [], [], 0, {"succeeded": 0, "failed": 0, "other": 0}
    user_count = tool_count = 0
    for r in recs:
        cls, eid = r["evidence_class"], r["evidence_id"]
        if r.get("memory_origin") or cls in ("MEMORY_RECALL", "TOOL_REQUEST", "MODEL_CLAIM", "DERIVED_CONTEXT"):
            continue
        if cls in ('USER_STATEMENT','TOOL_RESULT','SUPERVISOR_RECEIPT') and not r.get('independent'):
            continue
        if cls == "USER_STATEMENT":
            if r.get("privacy", {}).get("excluded"):
                continue
            lines.append(f"[{short(eid)} USER_DECLARED {(r.get('event_time') or '')[:19]}] User: {_one_line(r['content'], USER_CHARS)}")
            members.append(eid)
            user_count += 1
        elif cls in ("TOOL_RESULT", "SUPERVISOR_RECEIPT"):
            state = r["completion_state"]
            if tool_lines >= 60:
                extra["succeeded" if state == "succeeded" else "failed" if state in ("failed", "timeout") else "other"] += 1
                members.append(eid)
                continue
            if cls == "SUPERVISOR_RECEIPT":
                c = r.get("content") or {}
                line = (f"[{short(eid)} OWNER_REPORTED {state}] supervisor job={c.get('jobID')} attempt={c.get('attemptID')} "
                        f"state={c.get('state')} exit={c.get('exitCode')}")
            else:
                limit = OK_OUT_CHARS if state == "succeeded" else FAIL_OUT_CHARS
                ec = r.get("exit_code")
                out = "" if r.get("privacy", {}).get("excluded") else _one_line(r.get("content"), limit)
                if r.get('tool_observation') and not r.get('privacy', {}).get('excluded'):
                    out += ' [tool observation] ' + _one_line(r['tool_observation'], 1400)
                shown = ('call=' + str(r['tool_observation'].get('host_status')) +
                         ' reported=' + str(r['tool_observation'].get('reported_status')) +
                         ' assessment=' + str(r['tool_observation'].get('assessment'))
                         if r.get('tool_observation') else state)
                line = (f"[{short(eid)} TOOL_REPORTED {shown}{'' if ec is None else f' exit={ec}'}] "
                        f"{r.get('tool_name')}: {_args(r)}" + (f" -> {out}" if out else ""))
            lines.append(line)
            members.append(eid)
            tool_lines += 1
            tool_count += 1
        elif cls == "STATE_PROJECTION" and r["event_type"] == "provider_retry":
            c = r.get("content") or {}
            lines.append(f"[{short(eid)} SESSION_PROJECTED] provider {r.get('status')}: {_one_line(c, 120)}")
            members.append(eid)
        elif cls == "DERIVED_SUMMARY":
            lines.append(f"[{short(eid)} DERIVED_ONLY] context {r['event_type'].replace('_', ' ')} (summary not used as evidence)")
    if any(extra.values()):
        lines.append(f"(+{sum(extra.values())} more tool results: {extra['succeeded']} succeeded, {extra['failed']} failed/timeout, {extra['other']} other)")
    start = recs[0].get("event_time") if recs else closing.get("event_time")
    end = closing.get("event_time")
    title = (session_info or {}).get("title") or ""
    header = (f"Engineering episode. Project: {scope_label}. Session: \"{_one_line(title, 120)}\" ({session_id}). "
              f"Time: {(start or '')[:19]} to {(end or '')[:19]} UTC. Turn outcome: {turn.get('outcome') or 'unknown'}. "
              f"Lines are canonical evidence with [short-id AUTHORITY state].")
    body = header + "\n" + "\n".join(lines)
    if len(body) > EPISODE_DOC_CHARS:
        body = body[:EPISODE_DOC_CHARS - 40] + "\n…(episode truncated for extraction)"
    claims = [r for r in recs if r["evidence_class"] == "MODEL_CLAIM" and r.get("content")]
    claim_doc = None
    if claims:
        last = claims[-1]
        claim_doc = {"text": (f"Assistant narration at end of turn in project {scope_label}, session {session_id} "
                              f"({(end or '')[:19]} UTC). [{short(last['evidence_id'])} CLAIM_ONLY: model narrative, "
                              f"does not attest execution or success]\n" + _one_line(last["content"], CLAIM_DOC_CHARS)),
                     "member_ids": [last["evidence_id"]]}
    episode_id = "ep_" + hashlib.sha256(f"{session_id}\0{closing['source_record_id']}".encode()).hexdigest()[:32]
    revision = digest([sorted(members), claim_doc["member_ids"] if claim_doc else [], body])
    return {"episode_id": episode_id, "session_id": session_id, "scope_key": scope_key(closing),
            "closing_ref": closing["evidence_id"], "revision": revision, "event_time": end, "start_time": start,
            "outcome": turn.get("outcome"), "member_ids": members,
            "doc": {"text": body, "claims": claim_doc, "user_count": user_count, "tool_count": tool_count,
                    "start_time": start, "end_time": end, "title": title, "scope_label": scope_label},
            "deliverable": bool(user_count or tool_count)}
