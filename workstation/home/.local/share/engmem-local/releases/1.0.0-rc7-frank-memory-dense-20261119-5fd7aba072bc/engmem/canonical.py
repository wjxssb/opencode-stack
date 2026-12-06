"""Domain-aware canonical evidence normalization (production).

Evidence class and authority are assigned by the *source adapter*, never by
content. Authority is domain specific; there is no single universal ranking:

  execution outcome   : TOOL/HOST/SUPERVISOR/CWK receipt  >  model narration
  user preference     : the user's own statement is authoritative
  running process     : host / Supervisor observation
  code dependency     : current source / index (code layer, not this module)
  historical decision : user statement / ADR / canonical decision evidence

Every record keeps provenance (source system, record id, revision, hash) and
redaction findings. Redaction happens here, before any durable storage.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re

from .privacy import Redactor, excluded_placeholder
from .scope import Scope

SCHEMA_VERSION = "engineering-evidence/2"
PRODUCER_VERSION = "engmem-0.9.0"

CLASSES = {
    "user_message": "USER_STATEMENT",
    "assistant_message": "MODEL_CLAIM",
    "tool_requested": "TOOL_REQUEST",
    "tool_result": "TOOL_RESULT",
    "trace_tool_receipt": "TRACE_RECEIPT",
    "host_observation": "HOST_OBSERVATION",
    "supervisor_receipt": "SUPERVISOR_RECEIPT",
    "cwk_receipt": "CWK_RECEIPT",
    "native_summary": "DERIVED_SUMMARY",
    "acp_summary": "DERIVED_SUMMARY",
    "acp_block": "DERIVED_SUMMARY",
    "memory_recall": "MEMORY_RECALL",
    "synthetic_context": "DERIVED_CONTEXT",
    "projected_transition": "STATE_PROJECTION",
    "session_lineage": "STATE_PROJECTION",
    "provider_retry": "STATE_PROJECTION",
    "trace_lifecycle": "STATE_PROJECTION",
    "tombstone": "TOMBSTONE",
    # Core's obligation log as recorded in the verified owner journal (memory audit decision 2, 2026-10-19): a
    # read-only index of the requirement state Core decided. Core stays the authority; memory never sets it.
    "requirement_status": "REQUIREMENT_STATUS",
}
AUTHORITY = {
    "USER_STATEMENT": "USER_DECLARED", "MODEL_CLAIM": "CLAIM_ONLY", "TOOL_REQUEST": "REQUEST_ONLY",
    "TOOL_RESULT": "TOOL_REPORTED", "TRACE_RECEIPT": "TRACE_OBSERVED", "HOST_OBSERVATION": "HOST_OBSERVED",
    "SUPERVISOR_RECEIPT": "OWNER_REPORTED", "CWK_RECEIPT": "OWNER_REPORTED", "DERIVED_SUMMARY": "DERIVED_ONLY",
    "MEMORY_RECALL": "MEMORY_DERIVED", "DERIVED_CONTEXT": "DERIVED_ONLY", "STATE_PROJECTION": "SESSION_PROJECTED",
    "TOMBSTONE": "SOURCE_DELETION", "REQUIREMENT_STATUS": "OWNER_REPORTED",
}
# Which source adapter may assert which event types.
SOURCE_CAPABILITIES = {
    "opencode_projection": {"user_message", "assistant_message", "tool_requested", "tool_result", "supervisor_receipt",
                            "native_summary", "acp_summary", "memory_recall", "synthetic_context",
                            "projected_transition", "session_lineage", "provider_retry", "tombstone",
                            "requirement_status"},
    "trace_canonical": {"trace_tool_receipt", "trace_lifecycle", "tombstone"},
    "supervisor_journal": {"supervisor_receipt"},
    "cwk_ledger": {"cwk_receipt"},
    "acp_state": {"acp_block"},
    "engineering_memory": {"memory_recall"},
    "qualification_exec": {"tool_requested", "tool_result", "projected_transition"},
    "fixture": set(CLASSES),
}
# Domain of authority for each class (used by retrieval to decide what may answer what).
DOMAINS = {
    "USER_STATEMENT": ["user_preference", "historical_decision", "task_intent"],
    "TOOL_RESULT": ["execution_outcome"], "TRACE_RECEIPT": ["execution_outcome"],
    "SUPERVISOR_RECEIPT": ["execution_outcome", "process_state"], "CWK_RECEIPT": ["execution_outcome", "coordination"],
    "HOST_OBSERVATION": ["process_state"], "MODEL_CLAIM": [], "DERIVED_SUMMARY": [], "MEMORY_RECALL": [],
    "DERIVED_CONTEXT": [], "TOOL_REQUEST": [], "STATE_PROJECTION": ["session_state"], "TOMBSTONE": ["deletion"],
    "REQUIREMENT_STATUS": ["requirement_state"],
}
INDEPENDENT = {"USER_STATEMENT", "TOOL_RESULT", "TRACE_RECEIPT", "HOST_OBSERVATION", "SUPERVISOR_RECEIPT", "CWK_RECEIPT"}
OPTIONAL = ("parent_session_id", "task_id", "source_sequence", "event_time", "actor_id", "tool_call_id", "tool_name",
            "tool_status", "exit_code", "execution_identity", "valid_from", "valid_to", "message_id", "turn_ref")
COMPLETION_STATES = {"requested", "running", "succeeded", "failed", "timeout", "cancelled", "interrupted", "unknown"}
# Stored content budget per record. Storage policy, not a token budget: full bytes stay in the
# source system (OpenCode DB / Trace CAS); the record keeps head+tail and the full SHA256.
MAX_CONTENT_CHARS = 48_000


def cjson(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def chash(value) -> str:
    return hashlib.sha256(cjson(value).encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class SourceContext:
    source_system: str
    scope: Scope
    redactor: Redactor
    stream_id: str = ""
    extra: dict = field(default_factory=dict)


def _bound(text: str):
    if not isinstance(text, str) or len(text) <= MAX_CONTENT_CHARS:
        return text, None
    head, tail = text[: MAX_CONTENT_CHARS * 2 // 3], text[-MAX_CONTENT_CHARS // 3:]
    meta = {"stored": "head_tail", "original_chars": len(text),
            "original_sha256": hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()}
    return head + f"\n…[{len(text) - len(head) - len(tail)} chars omitted in capture; full bytes remain in source]…\n" + tail, meta


def completion_state(cls, status, exit_code, raw):
    status = str(status or "unknown").lower()
    if cls == "TOOL_REQUEST":
        return "requested"
    if cls not in ("TOOL_RESULT", "TRACE_RECEIPT", "SUPERVISOR_RECEIPT", "CWK_RECEIPT"):
        return "unknown"
    if status in ("timeout", "timed_out", "timed-out"):
        return "timeout"
    if status in ("cancelled", "canceled", "aborted"):
        return "cancelled"
    if status == "interrupted":
        return "interrupted"
    if status in ("running", "starting", "pending", "requested"):
        return "running" if status != "requested" else "requested"
    if exit_code is not None:
        return "succeeded" if exit_code == 0 else "failed"
    if status in ("failed", "error", "errored"):
        return "failed"
    if status in ("succeeded", "success", "completed", "done") and raw.get("outcome_attested") is True:
        return "succeeded"
    return "unknown"


def _code_origin(origin, redactor, *, excluded):
    """What the source context states of where a record came from in the code (sources.execution). Only the context sets it: a key in a raw record is ignored, as
    trust is, so no tool output or model text can state one. It stays out of the record's identity and hashes (put_records). A credential's path is never named, and an
    excluded record keeps its ids and no paths."""
    if not isinstance(origin, dict) or not origin:
        return None
    if excluded:
        return {k: origin[k] for k in ("step_id", "parent_step_id", "core_version", "core_version_from") if origin.get(k)} or None
    kept = dict(origin)
    if origin.get("files"):
        kept["files"] = [entry for entry in origin["files"] if not redactor.sensitive_paths(entry["path"])]
        omitted = len(origin["files"]) - len(kept["files"])
        if omitted:
            kept["files_omitted"] = kept.get("files_omitted", 0) + omitted
        if not kept["files"]:
            del kept["files"]
    return redactor.value(kept)


MEDIA_IDENTITY_ITEMS = 32


def _media_identity(entries, redactor, *, excluded):
    """What capture stated of a record's file items (media_identity.Identifier.item): where the bytes are, their hash, size,
    type, pixels or seconds. Like code_origin it stays out of the record's identity and hashes (store._without_origin): a
    record seen again by a release that states more or less of it is the same record, and what was stored first stands.
    An excluded record states none, and a credential's path is never named: that item is left out and counted."""
    if excluded or not isinstance(entries, list) or not entries:
        return None
    kept, omitted = [], 0
    for entry in entries[:MEDIA_IDENTITY_ITEMS]:
        if not isinstance(entry, dict):
            continue
        paths = [entry[k].split(": ", 1)[-1] for k in ("file", "origin") if isinstance(entry.get(k), str)]
        if paths and redactor.sensitive_paths(paths):
            omitted += 1
            continue
        kept.append(redactor.value(dict(entry)))
    omitted += max(0, len(entries) - MEDIA_IDENTITY_ITEMS)
    if omitted and kept:
        kept[-1] = {**kept[-1], "items_omitted": omitted}
    return kept or None


def normalize(raw: dict, ctx: SourceContext) -> dict:
    if ctx.source_system not in SOURCE_CAPABILITIES:
        raise ValueError("unregistered source adapter")
    event_type = raw.get("event_type")
    if event_type not in SOURCE_CAPABILITIES[ctx.source_system]:
        raise ValueError(f"source {ctx.source_system} cannot assert {event_type}")
    if not raw.get("source_record_id") or not raw.get("canonical_session_id"):
        raise ValueError("stable source record and session IDs required")
    cls = CLASSES[event_type]
    findings: list = []
    exclusion = None
    content = raw.get("content", "")
    # Only trusted source adapters supply this flag. It carries a conservative
    # causal privacy decision; a later assistant/tool echo is private too.
    if raw.get("privacy_exclusion"):
        exclusion = excluded_placeholder(str(raw["privacy_exclusion"]), content)
        content = ""
    # Whole-content exclusions first: private user messages, outputs of sensitive files.
    if cls == "USER_STATEMENT" and isinstance(content, str) and ctx.redactor.private_message(content):
        exclusion = excluded_placeholder("private_message", content)
        content = ""
    privacy_args = raw.get('privacy_probe_arguments', raw.get('tool_arguments'))
    sensitive = ctx.redactor.sensitive_paths(privacy_args) if privacy_args is not None else []
    if sensitive and cls in ("TOOL_RESULT", "TRACE_RECEIPT", "MEMORY_RECALL"):
        exclusion = excluded_placeholder("sensitive_path:" + ",".join(sorted(set(sensitive)))[:200], content)
        content = ""
    if not exclusion:
        content = ctx.redactor.value(content, findings)
    bounded = None
    if isinstance(content, str):
        content, bounded = _bound(content)
    else:
        text = cjson(content)
        if len(text) > MAX_CONTENT_CHARS:
            content, bounded = _bound(text)
    arguments = None if exclusion else (ctx.redactor.value(raw.get("tool_arguments"), findings)
                                        if raw.get("tool_arguments") is not None else None)

    scope = ctx.scope.as_dict()
    source_payload = {k: v for k, v in raw.items() if k not in ("recorded_at", "source_hash", "source_revision", "media_identity")}
    source_hash = raw.get("source_hash") or chash(source_payload)
    revision = str(raw.get("source_revision") or source_hash)
    sid, session = str(raw["source_record_id"]), str(raw["canonical_session_id"])
    identity = [scope["account_id"], scope["project_id"], scope["trust_domain"],
                ctx.source_system, sid, revision, session]
    if ctx.extra.get('trust_epoch_id'):identity.append(ctx.extra['trust_epoch_id'])
    evidence_id = "ev_" + chash(identity)
    exit_code = raw.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        exit_code = None
    derived = list(dict.fromkeys(raw.get("derived_from") or []))
    memory_origin = bool(raw.get("memory_origin") or cls == "MEMORY_RECALL")
    synthetic = bool(raw.get("synthetic") or cls in ("DERIVED_SUMMARY", "MEMORY_RECALL", "DERIVED_CONTEXT"))
    lineage_copy = bool(raw.get("fork_copy_of"))
    independent = cls in INDEPENDENT and not (derived or synthetic or memory_origin or lineage_copy or exclusion)
    record = {
        "evidence_id": evidence_id, "schema_version": SCHEMA_VERSION, **scope,
        "project_label": ctx.scope.project_label,
        "canonical_session_id": session, "source_system": ctx.source_system, "source_record_id": sid,
        "source_revision": revision, "source_hash": source_hash, "event_type": event_type,
        "recorded_at": raw.get("recorded_at") or datetime.now(timezone.utc).isoformat(),
        "actor_type": raw.get("actor_type") or {"USER_STATEMENT": "user", "MODEL_CLAIM": "assistant"}.get(cls, "system"),
        "content": content, "content_hash": chash(content), "evidence_class": cls,
        "authority_level": AUTHORITY[cls], "authority_domains": DOMAINS[cls],
        "derived_from": derived, "derived_from_refs": list(raw.get("derived_from_refs") or []),
        "completion_state": completion_state(cls, raw.get("tool_status") or raw.get("status"), exit_code, raw),
        "status": raw.get("status"), "tool_arguments": arguments,
        "supersedes": list(dict.fromkeys(raw.get("supersedes") or [])),
        "tombstones": list(dict.fromkeys(raw.get("tombstones") or [])),
        "independent": independent, "memory_origin": memory_origin, "synthetic": synthetic,
        "fork_copy_of": raw.get("fork_copy_of"),
        "lineage_status": raw.get("lineage_status") or ("declared" if derived else ("not_proven" if synthetic else "source")),
        "lineage": {"privacy": "excluded"} if exclusion else ctx.redactor.value(raw.get("lineage") or {}, findings),
        "privacy": {"policy": ctx.redactor.policy_version, "findings": findings, "excluded": exclusion,
                    "bounded": bounded},
        "producer": "engineering-memory-normalizer", "producer_version": PRODUCER_VERSION,
    }
    # Only the verified source context sets trust; raw model text cannot assert it.
    if ctx.extra.get('trust_epoch_id'):
        record['schema_version']='engineering-evidence/3'
        record.update(trust_epoch_id=ctx.extra['trust_epoch_id'],
                      trust_status=ctx.extra.get('trust_status','LEGACY_UNVERIFIED'),
                      owner_proof=ctx.extra.get('owner_proof') or {})
        if ctx.extra.get('promotion'):record['promotion']=ctx.extra['promotion']
        if record['trust_status'] not in ('TRUSTED_POST_T0','VALIDATED_PROMOTION'):
            record['independent']=False
    origin = _code_origin(ctx.extra.get('code_origin'), ctx.redactor, excluded=bool(exclusion))
    if origin:
        record['code_origin'] = origin
    media = _media_identity(raw.get('media_identity'), ctx.redactor, excluded=bool(exclusion)) if cls in ("TOOL_RESULT", "USER_STATEMENT") else None
    if media:
        record['media_identity'] = media
    for k in OPTIONAL:
        record[k] = (None if exclusion else ctx.redactor.value(raw.get(k), findings)) if k == "execution_identity" else raw.get(k)
    if raw.get('tool_observation') is not None and not exclusion:
        record['tool_observation'] = ctx.redactor.value(raw['tool_observation'], findings)
    record["exit_code"] = exit_code if cls in ("TOOL_RESULT", "TRACE_RECEIPT", "SUPERVISOR_RECEIPT", "CWK_RECEIPT") else None
    validate(record)
    return record


def validate(record):
    required = ["evidence_id", "schema_version", "account_id", "project_id", "workspace_id", "worktree_id",
                "trust_domain", "canonical_session_id", "source_system", "source_record_id", "source_revision",
                "source_hash", "event_type", "recorded_at", "content_hash", "evidence_class", "authority_level",
                "completion_state"]
    if any(record.get(k) in (None, "") for k in required):
        raise ValueError("missing canonical identity/provenance")
    if record["evidence_class"] not in AUTHORITY or record["authority_level"] != AUTHORITY[record["evidence_class"]]:
        raise ValueError("authority does not match evidence class")
    source, event = record["source_system"], record["event_type"]
    if event not in SOURCE_CAPABILITIES.get(source, ()) or CLASSES.get(event) != record["evidence_class"]:
        raise ValueError("source event capability or evidence class mismatch")
    if record.get("authority_domains") != DOMAINS[record["evidence_class"]]:
        raise ValueError("authority domains mismatch")
    if not isinstance(record["source_hash"], str) or not re.fullmatch(r"[a-f0-9]{64}", record["source_hash"]):
        raise ValueError("invalid source hash")
    identity = [record["account_id"], record["project_id"], record["trust_domain"],
                source, record["source_record_id"], record["source_revision"], record["canonical_session_id"]]
    if record.get('trust_epoch_id'):identity.append(record['trust_epoch_id'])
    expected_id = "ev_" + chash(identity)
    if record["evidence_id"] != expected_id:
        raise ValueError("evidence identity binding mismatch")
    if record.get("independent") and (record["evidence_class"] not in INDEPENDENT or any(
            record.get(k) for k in ("derived_from", "synthetic", "memory_origin", "fork_copy_of"))
            or (record.get("privacy") or {}).get("excluded")):
        raise ValueError("independent evidence metadata mismatch")
    if record.get("exit_code") is not None and (type(record["exit_code"]) is not int or record["evidence_class"] not in
            ("TOOL_RESULT", "TRACE_RECEIPT", "SUPERVISOR_RECEIPT", "CWK_RECEIPT")):
        raise ValueError("invalid exit-code authority")
    if record["completion_state"] not in COMPLETION_STATES:
        raise ValueError("invalid completion state")
    if record["content_hash"] != chash(record["content"]):
        raise ValueError("content hash mismatch")
    if record["evidence_id"] in record["derived_from"]:
        raise ValueError("self-referencing lineage")
    for key in ("event_time", "recorded_at", "valid_from", "valid_to"):
        if record.get(key):
            if datetime.fromisoformat(record[key].replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("timestamps require timezone")
    return record


def iso_millis(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()
    if isinstance(value, str):
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return d.isoformat() if d.tzinfo else None
    return None
