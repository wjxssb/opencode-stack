"""Read-only recall authorization from fresh owner and captured privacy proof.

No session content is returned. A capture lag intentionally suppresses recall;
directory membership or a public-looking query is not a privacy proof.
"""
from .privacy import POLICY_VERSION


class _Denied(Exception):
    def __init__(self, reason, status="unavailable"):
        self.reason, self.status = reason, status


def _binding(info):
    return (info.get("id"), info.get("projectID"), (info.get("location") or {}).get("directory"),
            info.get("parentID"), info.get("fork"), (info.get("time") or {}).get("updated"))


def privacy_allowed(api, store, session_id, directory):
    """Return {allowed,status,reason,checked_sessions}; failures contain no raw data.

    The bridge must call this before providers and again before returning a frame.
    Exact current owner revision and a completed policy-v2 privacy preflight are
    required for the requested session and every same-scope parent/fork ancestor.
    """
    checked = {}
    try:
        if not isinstance(session_id, str) or not session_id or not isinstance(directory, str) or not directory.startswith("/"):
            raise _Denied("privacy_invalid_binding")

        def visit(sid, project=None, path=()):
            if sid in path or len(path) >= 8:
                raise _Denied("privacy_ancestor_cycle_or_depth_limit")
            if sid in checked:
                return
            live = api.session(sid)
            if (not isinstance(live, dict) or live.get("id") != sid or not live.get("projectID")
                    or (live.get("location") or {}).get("directory") != directory
                    or project is not None and live.get("projectID") != project):
                raise _Denied("privacy_owner_scope_unproven")
            captured = store.session(sid)
            if not captured or not captured.get("backfill_done") or captured.get("deleted_at"):
                raise _Denied("privacy_capture_missing_or_incomplete")
            stored = captured.get("info") or {}
            privacy = stored.get("capture_privacy") or {}
            if privacy.get("private") is True:
                raise _Denied("private_conversation_lineage", "excluded")
            if (privacy.get("policy") != POLICY_VERSION or privacy.get("checked") is not True
                    or privacy.get("private") is not False
                    or privacy.get("coverage") != "current_visible_projection_and_verified_ancestors"):
                raise _Denied("privacy_policy_or_coverage_unproven")
            revision = (live.get("time") or {}).get("updated")
            if revision is None or _binding(live) != _binding(stored):
                raise _Denied("privacy_capture_stale")
            from .capture import millis
            if captured.get("captured_updated") != millis(revision):
                raise _Denied("privacy_capture_stale")
            checked[sid] = _binding(live)
            parents = {live.get("parentID"), (live.get("fork") or {}).get("sessionID")} - {None, ""}
            for parent in parents:
                if not isinstance(parent, str):
                    raise _Denied("privacy_parent_identity_unproven")
                visit(parent, live["projectID"], (*path, sid))

        visit(session_id)
        # Fence owner changes while walking the ancestor tree, with no cache.
        for sid, expected in checked.items():
            live = api.session(sid)
            if not isinstance(live, dict) or _binding(live) != expected:
                raise _Denied("privacy_owner_changed_during_check")
        return {"allowed": True, "status": "allowed", "reason": "current_capture_privacy_verified", "checked_sessions": len(checked)}
    except _Denied as exc:
        return {"allowed": False, "status": exc.status, "reason": exc.reason, "checked_sessions": len(checked)}
    except Exception:
        # Never disclose source/DB exceptions, IDs, query text or credentials.
        return {"allowed": False, "status": "unavailable", "reason": "privacy_proof_unavailable", "checked_sessions": len(checked)}
