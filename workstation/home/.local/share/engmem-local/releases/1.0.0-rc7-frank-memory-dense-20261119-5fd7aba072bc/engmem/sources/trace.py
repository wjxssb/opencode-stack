"""Trace CAS reader: read-only file access to Trace's authoritative event files.

Never opens Trace's SQLite index, never starts a Trace worker, never writes.
Event files are content addressed (evt_<sha256>.json); payload blobs are not
read (the tool output is already in the OpenCode projection); only event
envelopes with their payload hashes are used.

Produces:
  tool.after          -> trace_tool_receipt (TRACE_OBSERVED execution outcome)
  session.lifecycle   -> trace_lifecycle (execution started/succeeded/failed/interrupted/deleted)
  trace.capture_gap   -> explicit capture gap
  compaction w/ recovery_gap / observer_drop -> explicit gap
"""
from __future__ import annotations

import json
import hashlib
import os
import re
from pathlib import Path

from ..canonical import iso_millis
from .integrity import object_fields

KEEP = {"tool.after", "session.lifecycle", "trace.capture_gap", "compaction", "observer_drop", "recovery_gap"}


class TraceWorkspace:
    def __init__(self, root: Path, workspace_dir: Path):
        self.root = Path(root)
        self.dir = Path(workspace_dir)
        meta = json.loads((self.dir / "state" / "schema.json").read_text())
        self.workspace_path = meta["workspace"]
        self.workspace_id = meta["workspaceID"]

    @staticmethod
    def discover(root, directories):
        root = Path(root).expanduser()
        wanted = {str(Path(d)) for d in directories}
        found = []
        base = root / "workspaces"
        if not base.is_dir():
            return found
        for entry in os.scandir(base):
            schema = Path(entry.path) / "state" / "schema.json"
            try:
                meta = json.loads(schema.read_text())
            except (OSError, ValueError):
                continue
            if meta.get("workspace") in wanted:
                found.append(TraceWorkspace(root, Path(entry.path)))
        return found

    def events_mtime(self):
        try:
            return os.stat(self.dir / "events").st_mtime_ns
        except OSError:
            return None

    def list_names(self):
        try:
            return [e.name for e in os.scandir(self.dir / "events") if e.name.startswith("evt_") and e.name.endswith(".json")]
        except OSError:
            return []

    def small_payload(self, event, limit=8192):
        """Read a small hash-verified payload blob (gap markers only)."""
        p = event.get("payload") or {}
        ref, sha = p.get("ref", ""), p.get("sha256", "")
        if not re.fullmatch(r'[a-f0-9]{64}', sha) or ref != 'blob_' + sha or (p.get("bytes") or 0) > limit:
            return None
        try:
            with (self.dir / "blobs" / sha[:2] / sha).open('rb') as source:
                raw = source.read(limit + 1)
        except OSError:
            return None
        import hashlib
        if len(raw) > limit or hashlib.sha256(raw).hexdigest() != sha or p.get('bytes') != len(raw):
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def read(self, name):
        if not re.fullmatch(r'evt_[a-f0-9]{64}\.json', name):
            raise ValueError('trace_event_name_invalid')
        path = self.dir / "events" / name
        if path.is_symlink():
            raise ValueError('trace_event_symlink_refused')
        with open(path, "rb") as f:
            raw = f.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("trace_event_too_large")
        event, fields = object_fields(raw.decode('utf-8'))
        body = '{' + ','.join(key + ':' + value for field, key, value in fields if field not in ('at', 'ref')) + '}'
        if (event.get("ref") != name[:-5] or event.get('schema') != 1 or event.get('workspaceID') != self.workspace_id
                or 'evt_' + hashlib.sha256(body.encode()).hexdigest() != name[:-5]):
            raise ValueError("trace_event_integrity_mismatch")
        return event


def expand_event(event, *, recorded_at, payload=None):
    """Return (raw_record | None, gap | None) for one Trace envelope."""
    t = event.get("type")
    host = event.get("host") or {}
    session = host.get("sessionID")
    at = iso_millis(event.get("at"))
    ref = event.get("ref")
    if t == "tool.after" and session:
        status = event.get("status")
        content = {"tool": event.get("tool"), "callID": event.get("callID"), "status": status,
                   "outputs": [{"sha256": o.get("sha256"), "bytes": o.get("bytes")} for o in event.get("outputs") or []],
                   "callKey": event.get("callKey")}
        return ({"canonical_session_id": session, "source_record_id": ref, "event_type": "trace_tool_receipt",
                 "event_time": at, "recorded_at": recorded_at, "content": content, "message_id": host.get("messageID"),
                 "tool_call_id": event.get("callID"), "tool_name": event.get("tool"),
                 "tool_status": "failed" if status == "error" else ("observed_completed" if status == "completed" else status),
                 "status": status, "source_hash": ref[4:], "source_revision": ref[4:],
                 "lineage": {"caused_by": event.get("caused_by"), "occurrence": event.get("occurrence_id")}}, None)
    if t == "session.lifecycle" and session:
        lc = event.get("lifecycle")
        return ({"canonical_session_id": session, "source_record_id": ref, "event_type": "trace_lifecycle",
                 "event_time": at, "recorded_at": recorded_at, "content": {"lifecycle": lc, "hostEventID": event.get("hostEventID")},
                 "status": lc, "source_hash": ref[4:], "source_revision": ref[4:]}, None)
    if t in ("trace.capture_gap", "observer_drop", "recovery_gap"):
        detail = {k: (payload or {}).get(k) for k in ("reason", "component", "ranges", "status", "unresolved_count") if (payload or {}).get(k) is not None}
        return None, {"code": "trace_" + t.replace(".", "_"), "trace_ref": ref, "session": session or event.get("session"),
                      "at": at, "session_seq": event.get("session_seq"), "detail": detail}
    if t == "compaction" and (event.get("compact") or {}).get("recovery_gap"):
        return None, {"code": "trace_compaction_recovery_gap", "trace_ref": ref, "session": session, "at": at,
                      "detail": {"recovery_gap": event["compact"].get("recovery_gap")}}
    return None, None
