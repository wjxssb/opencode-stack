"""The OpenCode call context on gateway jobs: a job keeps the calling tool call's ids (capkit CallContext.trace_ids);
each worker job gets a span of its own in the same trace, derived (not random), so a retry of a segment gets the
same span and the worker's record joins the host's trace."""
import hashlib


def child(trace, job_id, segment):
    t = dict(trace or {})
    tid, parent = t.get("trace_id"), t.get("parent_span_id")
    out = {k: t[k] for k in ("trace_id", "tool_call_id", "root_session_id", "capability_id") if t.get(k)}
    out["job_id"], out["segment"] = job_id, segment
    if tid and parent:
        span = hashlib.sha256(f"{parent}\0{job_id}\0{segment}".encode()).hexdigest()[:16]
        out.update(parent_span_id=parent, span_id=span, traceparent=f"00-{tid}-{span}-01")
    return out
