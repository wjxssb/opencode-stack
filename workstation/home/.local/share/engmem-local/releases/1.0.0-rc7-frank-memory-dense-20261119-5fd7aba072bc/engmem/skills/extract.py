"""Conservative custom extractor: observed actions -> DRAFT, no model calls.

The caller supplies task boundaries, intent and safety conditions. Observed
failed commands are retained as failure evidence, never presented as a proven
recovery. Tencent/ReMe model proposals may use the same ledger draft interface.
"""
from ..store import digest, jdump
from .ledger import GateError, exact_scope


def extract_observed(ledger, scope, episode_ids, *, skill_id, name, trigger, preconditions,
                     required_permissions, environment, checkpoints, validation, abort_conditions, rollback, version=1):
    scope = exact_scope(scope)
    episodes = [ledger._episode(eid, scope) for eid in episode_ids]
    records = {}
    for ep in episodes:
        for eid in ep["member_ids"]:
            try:
                r = ledger._record(eid, scope)
            except GateError:
                continue
            if r.get("evidence_class") in ("TOOL_RESULT", "TRACE_RECEIPT", "SUPERVISOR_RECEIPT", "CWK_RECEIPT"):
                records[eid] = r
    steps, failures = [], []
    for eid, r in records.items():
        action = r.get("tool_name") or r["evidence_class"]
        arguments = r.get("tool_arguments") or {}
        if len(jdump(arguments)) > 2000:
            raise GateError("observed action too large for a safe draft; curate it explicitly")
        state = ledger._outcome(r)
        if state == "succeeded":
            steps.append({"action": action + ": " + jdump(arguments), "evidence": [eid], "observed_outcome": "succeeded"})
        elif state in ("failed", "timeout", "cancelled", "interrupted"):
            failures.append({"evidence_id": eid, "tool": action, "observed_outcome": state, "exit_code": r.get("exit_code")})
    sop = {"skill_id": skill_id, "name": name, "version": version, "trigger": trigger, "scope": scope,
           "trust_epoch_id": ledger.trusted_epoch_id(),
           "environment": environment, "required_permissions": required_permissions, "preconditions": preconditions,
           "steps": steps, "checkpoints": checkpoints, "validation": validation, "abort_conditions": abort_conditions,
           "rollback": rollback, "known_failures": failures, "source_episode_ids": list(episode_ids),
           "source_evidence_ids": list(records), "source_hashes": {eid: r["source_hash"] for eid, r in records.items()},
           "extractor": "engmem-custom-observed/1", "extraction_claim": "observed_actions_only_no_generalization"}
    return ledger.draft(sop)
