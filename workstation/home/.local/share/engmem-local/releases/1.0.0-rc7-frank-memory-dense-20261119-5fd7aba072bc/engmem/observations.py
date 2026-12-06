"""Read-only domain observations from registered tools' canonical result bytes.

A completed tool call and a completed durable research job are different facts.
These fields describe a historical snapshot; they never replace call completion,
grant execution authority, or establish that a remembered task is still running.
"""
from __future__ import annotations

import json
import re


RESEARCH_TOOLS = frozenset("deep-research_" + name for name in (
    "start_research", "wait_research", "get_research_status", "cancel_research",
    "deep_research", "write_report",
))
JOB_STATES = frozenset(("queued", "running", "cancel_requested", "completed", "failed", "cancelled", "interrupted"))
PHASES = frozenset((
    "queued", "ingesting", "researching", "capturing_visual_sources", "visual_review", "completed",
    "completed_with_visual_limits", "report_writing", "report_failed", "cancel_requested",
    "locally_stopped", "deadline_exceeded", "failed", "interrupted",
))
OBSERVATION_STATUSES = frozenset(("success", "pending", "error"))
FAILED_JOB_STATES = frozenset(("failed", "cancelled", "interrupted"))
MAX_OBSERVATION_CHARS = 48_000
HISTORY_READERS = frozenset(("trace_find", "trace_expand"))


def tool_observation(state):
    """Universal historical tool interpretation; never an execution authority.

    The host status stays separate from a tool's business status. Whole JSON
    and Trace's bounded annotation are reported evidence, not task verification.
    """
    meta = state.get('metadata') or {}
    annotation = meta.get('tool_observation')
    value = None
    parts = state.get('content') or []
    text = '\n'.join(p.get('text', '') for p in parts if isinstance(p, dict) and p.get('type') == 'text')
    if state.get('status') == 'error':
        text = (state.get('error') or {}).get('message') or text
    if isinstance(text, str) and len(text) <= MAX_OBSERVATION_CHARS:
        try:
            value = json.loads(text, object_pairs_hook=_object, parse_constant=_nonfinite)
        except (ValueError, TypeError, RecursionError):
            pass
    if not isinstance(value, dict):
        value = ((meta.get('mcp') or {}).get('returned') or {}).get('structured')
    value = value if isinstance(value, dict) else {}
    reported = annotation if isinstance(annotation, dict) and annotation.get('schema') == 1 else value
    status = reported.get('reported_status', reported.get('status'))
    status = status[:80] if isinstance(status, str) else None
    reason = reported.get('reason')
    reason = reason[:600] if isinstance(reason, str) else 'No structured task outcome was reported.'
    assessment = reported.get('assessment')
    if assessment not in ('NOT_EXECUTED', 'NOT_PROVEN', 'PARTIAL', 'CALL_COMPLETED'):
        lower = (status or '').lower()
        assessment = ('NOT_EXECUTED' if lower == 'denied' else 'PARTIAL' if lower == 'partial'
                      else 'NOT_PROVEN' if state.get('status') == 'error' or lower in
                      ('error', 'failed', 'pending', 'running', 'queued', 'unknown', 'unavailable', 'unsupported')
                      else 'CALL_COMPLETED')
    result = {'host_status': state.get('status', 'unknown'), 'reported_status': status,
              'assessment': assessment, 'reason': reason, 'task_success': 'NOT_PROVEN',
              'authority': 'tool_reported', 'semantics': 'historical_result_not_live_state'}
    mcp = meta.get('mcp')
    if isinstance(mcp, dict):
        result['mcp'] = {k: mcp[k] for k in ('server', 'tool') if isinstance(mcp.get(k), str)}
        receipt = (mcp.get('_meta') or {}).get('utp-unified')
        if isinstance(receipt, dict):
            result['evidence'] = {k: receipt[k] for k in ('artifact_id', 'path', 'sha256', 'bytes') if k in receipt}
        if mcp.get('tool') == 'evidence.get' or (mcp.get('_meta') or {}).get('historical_readback') is True:
            result['independent_corroboration'] = False
    return result


def historical_readback(record):
    """A successful history read attests retrieval, not another corroboration.

    It may contain old user statements, receipts or model claims. Their original
    authority cannot be recovered by treating the wrapper as a fresh execution.
    """
    if (record.get("evidence_class") == "TOOL_RESULT" and record.get("event_type") == "tool_result"
            and record.get("tool_name") in HISTORY_READERS):
        return {"kind": "historical_readback", "independent_corroboration": False,
                "semantics": "retrieved_content_retains_original_authority"}
    return None


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_observation_field")
        value[key] = item
    return value


def _nonfinite(_):
    raise ValueError("nonfinite_observation")


def research_observation(record):
    """Read only a registered tool's whole, untruncated top-level JSON result.

    The evidence store has already authenticated and redacted these bytes. No
    input arguments, nested raw metadata, prose citations or engine summaries
    can supply an observed state. Bounded/unknown results remain unclassified.
    """
    if (record.get("evidence_class") != "TOOL_RESULT" or record.get("event_type") != "tool_result"
            or record.get("tool_name") not in RESEARCH_TOOLS
            or (record.get("privacy") or {}).get("excluded")
            or (record.get("privacy") or {}).get("bounded")):
        return None
    text = record.get("content")
    if not isinstance(text, str) or len(text) > MAX_OBSERVATION_CHARS:
        return None
    try:
        value = json.loads(text, object_pairs_hook=_object, parse_constant=_nonfinite)
    except (ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("status"), str)
            or value["status"] not in OBSERVATION_STATUSES):
        return None
    identity = value.get("research_id")
    if identity is not None and (not isinstance(identity, str)
            or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", identity)):
        return None
    state = value.get("job_status")
    phase = value.get("phase")
    state = state if isinstance(state, str) and state in JOB_STATES else "unknown"
    phase = phase if isinstance(phase, str) and phase in PHASES else "unknown"
    available = value.get("report_available")
    report = ("failed" if phase == "report_failed" else "pending" if phase == "report_writing"
              else "available" if available is True else "unavailable" if available is False else "unknown")
    observation = {
        "kind": "deep_research", "observer_status": value["status"],
        "job_state": state, "phase": phase, "report_state": report,
        "semantics": "historical_snapshot_not_live_state", "requires_live_status_check": True,
    }
    if identity is not None:
        observation["research_id"] = identity
    if record.get("event_time"):
        observation["observed_at"] = record["event_time"]
    count = value.get("source_count")
    if type(count) is int and 0 <= count <= 1_000_000:
        observation["source_count"] = count
    error = value.get("error")
    code = error.get("type") if isinstance(error, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", code):
        observation["error_code"] = code
    return observation


def observation_text(observation):
    fields = ["observed job=" + observation["job_state"], "phase=" + observation["phase"],
              "report=" + observation["report_state"]]
    if "source_count" in observation:
        fields.append("sources=" + str(observation["source_count"]))
    if "error_code" in observation:
        fields.append("error=" + observation["error_code"])
    if observation["observer_status"] == "error":
        fields.append("observation error; job outcome may be unknown")
    return "; ".join(fields) + "; historical snapshot, recheck live task status"


def unsuccessful_observation(observation):
    return bool(observation and (observation["job_state"] in FAILED_JOB_STATES
                                or observation["observer_status"] == "error"
                                or observation["report_state"] == "failed"))
