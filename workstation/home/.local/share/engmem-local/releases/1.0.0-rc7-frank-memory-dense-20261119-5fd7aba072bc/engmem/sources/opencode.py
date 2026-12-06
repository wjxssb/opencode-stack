"""OpenCode projection source: read-only multi-session export over the public API.

Only GET, only loopback, no proxy, no redirects, bounded bytes and time.
Records produced here are raw: the normalizer applies privacy policy before
anything is stored.

Lineage handling
- child/subagent/Review sessions: ``parentID`` -> session_lineage record.
- forks: ``fork={sessionID, boundary}``. The host copies the parent's settled
  prefix into the fork under deterministic IDs ``<msg_from_fork_event>_<seq>``
  with byte-identical data. Copies are never independent evidence in the
  child; each copy is aliased to the parent's message with the same data hash
  (alias proof = deterministic copy ID + identical body hash + parent prefix
  membership). Unmatched copies become an explicit gap.
- foreign ``sessionID`` on a message: quarantined, never ingested.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath, PureWindowsPath

from ..canonical import iso_millis

SESSION_RE = re.compile(r"ses_[A-Za-z0-9_-]+")
FORK_COPY_RE = re.compile(r"^msg_[A-Za-z0-9]+_(\d+)$")
SUPERVISOR_TOOLS = {"shell", "supervisor_wait", "visual_job"}
# Tools that run an OS process: wrapper completion is NOT command success; an exit code is required.
PROCESS_TOOLS = {"shell", "bash", "execute", "visual_job", "supervisor_wait"}
MEMORY_TOOLS = {"engineering_memory_recall", "engineering_memory_search", "engineering_memory_status"}
ABORT_TYPES = {"aborted"}


class ExportError(ValueError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        raise ExportError("redirect_refused")


_UNRESOLVED = object()


def _absolute(path):
    return isinstance(path, str) and (PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute())


def media_archive_dir(info):
    """The server's media archive directory from its /api/info body: ``paths.mediaArchive`` (core 05d61db),
    else the default under ``paths.home`` (older servers), else None. Only absolute paths count."""
    paths = info.get("paths") if isinstance(info, dict) else None
    paths = paths if isinstance(paths, dict) else {}
    if _absolute(paths.get("mediaArchive")):
        return paths["mediaArchive"].rstrip("/\\")
    if _absolute(paths.get("home")):
        return paths["home"].rstrip("/\\") + "/.local/share/opencode/media-archive"
    return None


class OpenCodeAPI:
    """Read-only, allowlisted client for the local OpenCode server."""

    def __init__(self, base_url, password, *, timeout=8.0, max_bytes=16_000_000):
        u = urllib.parse.urlsplit(base_url)
        try:
            loopback = ipaddress.ip_address(u.hostname or "").is_loopback
        except ValueError:
            loopback = False
        if u.scheme != "http" or not loopback or not u.port or u.path not in ("", "/"):
            raise ExportError("loopback_origin_required")
        self.base = base_url.rstrip("/")
        self.timeout, self.max_bytes = timeout, max_bytes
        self._auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.requests = 0
        self.registry = None
        self.remote_registry = False
        self._media_archive = _UNRESOLVED

    @classmethod
    def from_registry(cls, registry, **kw):
        # The managed service registration (service.json) publishes `url`;
        # older local registrations publish `hostname`/`port`.
        cfg = json.loads(Path(registry).expanduser().read_text())
        if "url" in cfg:
            if "port" in cfg or "hostname" in cfg:
                raise ExportError("ambiguous_registry_endpoint")
            base = cfg["url"]
        else:
            base = f"http://{cfg.get('hostname', '127.0.0.1')}:{int(cfg['port'])}"
        api=cls(base,cfg['password'],**kw)
        api.registry=Path(registry).expanduser()
        api.remote_registry=cfg.get('schema')=='opencode.ssh.owner-registration.v1'
        if api.remote_registry:
            from .remote_owner import private_json
            private_json(api.registry,65536)
        return api

    def _allowed(self, path, params):
        if path in ("/api/session",):
            return set(params) <= {"limit", "order", "cursor", "directory", "parentID", "search"}
        if path in ("/api/session/active", "/api/info"):
            return not params
        m = re.fullmatch(r"/api/session/(ses_[A-Za-z0-9_-]+)(/message)?", path)
        if m:
            return set(params) <= ({"limit", "order", "cursor"} if m.group(2) else set())
        return False

    def get(self, path, params=None):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if not self._allowed(path, params):
            raise ExportError("route_not_allowlisted")
        if self.registry is not None:
            if self.remote_registry:
                from .remote_owner import private_json
                cfg,_=private_json(self.registry,65536)
                if cfg.get('schema')!='opencode.ssh.owner-registration.v1':raise ExportError('remote_registry_schema_changed')
                if cfg.get('url','').rstrip('/')!=self.base:raise ExportError('remote_registry_endpoint_changed')
                password=cfg.get('password')
                if not isinstance(password,str) or not password or re.search(r'[\x00-\x1f\x7f]',password):
                    raise ExportError('remote_registry_password_invalid')
                self._auth='Basic '+base64.b64encode(('opencode:'+password).encode()).decode()
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, method="GET", headers={"Authorization": self._auth, "Accept": "application/json"})
        started = time.monotonic()
        self.requests += 1
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                chunks, size = [], 0
                while True:
                    if time.monotonic() - started > self.timeout * 3:
                        raise ExportError("read_deadline_exceeded")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ExportError("response_byte_limit")
                    chunks.append(chunk)
        except ExportError:
            raise
        except urllib.error.HTTPError as exc:
            raise ExportError(f"http_status_{exc.code}", exc.code) from None
        except (OSError, ValueError) as exc:
            raise ExportError("unavailable_" + type(exc).__name__) from None
        try:
            return json.loads(b"".join(chunks))
        except ValueError:
            raise ExportError("invalid_json") from None

    def media_archive(self):
        """Absolute media archive directory of this server (media_archive_dir of GET /api/info), or None.

        Fetched once per client. A missing route (an older server) is cached as None; any other failure raises
        ExportError and the next call asks again, so a passing outage never fixes a host-relative form."""
        if self._media_archive is _UNRESOLVED:
            try:
                info = self.get("/api/info")
            except ExportError as exc:
                if exc.status not in (404, 405):
                    raise
                info = None
            self._media_archive = media_archive_dir(info)
        return self._media_archive

    # Convenience wrappers --------------------------------------------------
    def sessions(self, *, directory=None, limit=200, max_pages=50):
        cursor, out = None, []
        for _ in range(max_pages):
            page = self.get("/api/session", {"limit": limit, "order": None if cursor else "desc",
                                             "cursor": cursor, "directory": directory})
            out.extend(page.get("data", []))
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor:
                break
        if cursor:
            raise ExportError("session_listing_page_limit")
        return out

    def session(self, session_id):
        if not SESSION_RE.fullmatch(session_id):
            raise ExportError("invalid_session_id")
        return self.get(f"/api/session/{session_id}").get("data")

    def messages_page(self, session_id, *, cursor=None, order="desc", limit=200):
        """Adaptive page size: halve on byte overflow; a single message may use a larger cap."""
        while True:
            try:
                saved = self.max_bytes
                if limit == 1:
                    self.max_bytes = max(self.max_bytes, 96_000_000)
                return self.get(f"/api/session/{session_id}/message",
                                {"limit": limit, "cursor": cursor, "order": None if cursor else order})
            except ExportError as exc:
                if str(exc) != "response_byte_limit" or limit == 1:
                    raise
                limit = max(1, limit // 4)
            finally:
                self.max_bytes = saved


def _base(message, info, recorded_at):
    return {"canonical_session_id": info["id"], "parent_session_id": info.get("parentID"),
            "message_id": message["id"], "event_time": iso_millis((message.get("time") or {}).get("created")),
            "recorded_at": recorded_at, "derived_from": [], "synthetic": False, "memory_origin": False,
            "lineage_status": "source"}


def body_hash(message):
    """Hash of the message data excluding identity, used for fork alias proofs."""
    return digest({k: v for k, v in message.items() if k not in ("id", "sessionID")})


# Core's note naming a lossless original: "...lossless original (N bytes): <archive>" (prompt.ts description, which also
# writes "Lossless original ...", or tool.ts text item "[image ...; lossless original (N bytes): <archive>]"). <archive> is
# a media:<hash> handle since 2026-11-05, a full path in older notes. It never includes the "]".
ORIGINAL_RE = re.compile(r"lossless original \(\d+ bytes\): ([^\s\]]+)", re.I)
# The raw record key of what capture states of a record's file items (media_identity.Identifier.item), outside its revision.
MEDIA_IDENTITY = "media_identity"
ORIGINAL_BYTES_RE = re.compile(r"lossless original \((\d+) bytes\): ([^\s\]]+)", re.I)
# Host-relative archive, used only when the server names neither paths.mediaArchive nor paths.home (or capture
# has no API). It is never written unlabelled: "~" is the home of the labelled host (UNRESOLVED_ARCHIVE_HOST, or
# the SSH view's archive_host).
MEDIA_ARCHIVE = "~/.local/share/opencode/media-archive"
UNRESOLVED_ARCHIVE_HOST = "opencode-server"
# tool.ts's text item for an image the model is shown resized (media-archive.ts note(): the name is written raw,
# not JSON-escaped). What follows "shown" is free text since describeReduction states the sizes and limits: a fixed phrase
# here missed those notes, and the reference named the reduced copy. Notes for images never shown ("was not shown to the
# model: ...") stand for no file item.
RESIZED_NOTE_RE = re.compile(r'\[image (?:"(.*)" )?(?:is )?shown\b[^\[\]]*?; lossless original \(\d+ bytes\): ([^\s\]]+)\]', re.S)
NOTE_MAX = 4096  # a note is one line (name + path); longer text is tool output, never matched against these
ARCHIVE_NOTE_RE = re.compile(r"\[image .*; (?:lossless original \(\d+ bytes\): \S+|its original could not be archived)\]", re.S)


def _item_name(item):
    return item.get("name") if isinstance(item.get("name"), str) and item.get("name") else None


def _resized_originals(items):
    """{index of a file item: archive path of its lossless original} from core's resized-image notes.

    tool.ts puts each note right after its file item; CodeMode puts all inner calls' notes after all its
    files. So a run of file items is followed by a run of archive notes, and a note belongs to the file of
    that run with the same name (both unnamed counts as the same name). A note is used only when that name
    is unique on both sides: one image never takes another image's original. Decode or size failures keep
    only their note and no file item, so they are never candidates."""
    out, i = {}, 0
    while i < len(items):
        if not (isinstance(items[i], dict) and items[i].get("type", "file") == "file"):
            i += 1
            continue
        start = i
        while i < len(items) and isinstance(items[i], dict) and items[i].get("type", "file") == "file":
            i += 1
        files = range(start, i)
        notes = []
        j = i
        while (j < len(items) and isinstance(items[j], dict) and items[j].get("type") == "text"
               and isinstance(items[j].get("text"), str) and len(items[j]["text"]) <= NOTE_MAX
               and ARCHIVE_NOTE_RE.fullmatch(items[j]["text"])):
            m = RESIZED_NOTE_RE.fullmatch(items[j]["text"])
            if m:
                notes.append((m.group(1) or None, m.group(2)))
            j += 1
        for k in files:
            name = _item_name(items[k])
            owners = [f for f in files if _item_name(items[f]) == name]
            paths = [path for note_name, path in notes if note_name == name]
            if len(owners) == 1 and len(paths) == 1:
                out[k] = paths[0]
    return out


def archive_host_for(scope):
    """Host label for media references of a session in this scope, or None.

    In an SSH view (trust domain ``ssh:<host>``) tools run on the host but the
    controller archives every attachment and every image the model saw, so a
    content-hash reference is labelled "controller". Elsewhere references stay
    unlabelled. Every expand_message call site computes it here."""
    domain = scope.as_dict().get("trust_domain") if hasattr(scope, "as_dict") else (scope or {}).get("trust_domain")
    return "controller" if isinstance(domain, str) and domain.startswith("ssh:") else None


def _media_refs(items, verb, *, archive_host=None, item_host=None, media_archive=None, identify=None, identities=None,
                event_time=None):
    """One line per attachment or non-text tool result item. Their bytes never enter memory (sources.owner
    excludes them); the line keeps that they existed, their type and name, and the path that leads back to the
    original, so a recalled turn says "the user attached a screenshot at …" rather than nothing.

    The archived copy is preferred over a source path (/tmp, Downloads) that can disappear: the original named
    by core's "lossless original" note (in the item's description or, for a resized tool image, the note that
    _resized_originals pairs with it), else the content-hash archive path of base64 inline data. A source URI is kept as "originally".
    ``archive_host``/``item_host`` (SSH views only) label hash-derived and explicit item paths with the host
    that holds them; with None the output carries no labels.
    ``media_archive``: the capturing server's absolute archive directory, or a callable returning it or None
    (OpenCodeAPI.media_archive: called only when a hash reference is written). Without one, a hash reference is
    the host-relative MEDIA_ARCHIVE form, labelled with archive_host or UNRESOLVED_ARCHIVE_HOST.
    ``identify`` (media_identity.Identifier) and ``identities`` (a list): each item's identity (path, sha256, bytes, mime,
    pixels or seconds) is appended to the list. The lines are the same with or without them: an identity is stated beside a
    record, never in its text, so a record seen again is the same record (canonical._media_identity)."""
    items = items if isinstance(items, list) else []
    resized = _resized_originals(items)
    lines = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type", "file") != "file":
            continue
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        uri = source.get("uri") if source.get("type") == "uri" else item.get("uri") or item.get("path")
        origin = uri if isinstance(uri, str) and uri and not uri.startswith("data:") else None
        note = item.get("description") if isinstance(item.get("description"), str) else ""
        described = ORIGINAL_RE.search(note)
        if isinstance(item.get("data"), str):
            data = item["data"]
        elif isinstance(uri, str) and uri.startswith("data:") and ";base64," in uri[:uri.find(",") + 1]:
            data = uri[uri.find(",") + 1:]
        else:
            data = None  # no bytes, or a data: URI that is not base64 (never archived by core)
        # A resized tool image: history holds the reduced copy; core's note names the lossless original.
        archived, hashed = (described.group(1) if described else resized.get(i)), False
        noted = archived
        host = archive_host
        raw = digest_hex = None
        if archived is None and data:
            try:
                raw = base64.b64decode(data, validate=False)
                digest_hex = hashlib.sha256(raw).hexdigest()
            except (ValueError, TypeError):
                digest_hex = None
            if digest_hex:
                ext = re.sub(r"[^a-z0-9]", "", str(item.get("mime") or "").split("/")[-1].lower())[:8] or "bin"
                if callable(media_archive):
                    media_archive = media_archive()  # once per call; ExportError propagates (capture retries)
                root = media_archive if isinstance(media_archive, str) and _absolute(media_archive) else None
                if root is None:
                    root, host = MEDIA_ARCHIVE, archive_host or UNRESOLVED_ARCHIVE_HOST
                archived, hashed = f"{root}/{digest_hex}.{ext}", True
        if host and archived and hashed:
            archived = f"{host}: {archived}"
        source_path = origin
        if item_host and origin:
            origin = f"{item_host}: {origin}"
        where = (f"{archived}; originally {origin}" if archived and origin else archived or origin) or "inline, no path"
        name = item.get("name") if isinstance(item.get("name"), str) else ""
        if identify is not None and identities is not None:
            said = ORIGINAL_BYTES_RE.search(note) if described else None
            try:
                found = identify.item(kind=verb, mime=item.get("mime"), name=name or None, raw=raw if digest_hex else None,
                                      digest_hex=digest_hex, archived=noted, origin=source_path, origin_host=item_host,
                                      note_bytes=int(said.group(1)) if said else None, event_time=event_time)
            except Exception:
                found = None  # an identity is never worth a capture
            if found:
                identities.append(found)
        note = " ".join(note.split())
        lines.append(f"[{verb} {item.get('mime') or 'file'}{' ' + json.dumps(name, ensure_ascii=False) if name else ''}"
                     f" ({where}){': ' + note[:200] if note else ''}; bytes not stored in memory]")
    return lines


def expand_message(message, info, *, recorded_at, turn_ref=None, archive_host=None, media_archive=None, identify=None):
    """Map one projected message to raw records. Typed host fields only.

    ``archive_host``: archive_host_for(scope) of the capturing scope (None outside SSH views).
    ``media_archive``: the capturing server's archive directory or OpenCodeAPI.media_archive (see _media_refs).
    ``identify``: a media_identity.Identifier. A record with file items then carries ``media_identity``, one entry per item,
    set after its source_revision and outside it (MEDIA_IDENTITY): it is what capture stated beside the record."""
    if not isinstance(message, dict) or not isinstance(message.get("id"), str):
        raise ExportError("invalid_projected_message")
    mid, kind = message["id"], message.get("type")
    records, gaps = [], []
    owner = message.get("sessionID")
    if owner is not None and owner != info["id"]:
        return [], [{"code": "foreign_owner_quarantined", "message_id": mid, "owner": owner,
                     "source_hash": digest(message), "quarantined": True}]

    def emit(event_type, suffix, source, *, media_identity=None, **fields):
        rec = {**_base(message, info, recorded_at), "source_record_id": mid + suffix, "event_type": event_type,
               "turn_ref": turn_ref, **copy.deepcopy(fields)}
        rec["source_hash"] = digest(source)
        rec["source_revision"] = digest({k: v for k, v in rec.items() if k != "recorded_at"})
        if media_identity:
            rec[MEDIA_IDENTITY] = media_identity
        records.append(rec)

    def refs(items, verb, identities, **kw):
        return _media_refs(items, verb, archive_host=archive_host, media_archive=media_archive, identify=identify,
                           identities=identities, event_time=iso_millis((message.get("time") or {}).get("created")), **kw)

    if kind == "user":
        # Attachment bodies are never part of the record: its content is the text only.
        attached = []
        emit("user_message", "", {"text": message.get("text"), "files": message.get("files")},
             content="\n".join([message.get("text") or "", *refs(message.get("files"), "attached", attached,
                                                                   item_host="controller" if archive_host else None)]).strip(),
             status="received", media_identity=attached)
    elif kind == "assistant":
        t = message.get("time") or {}
        texts = [p.get("text", "") for p in message.get("content", []) if p.get("type") == "text" and p.get("text")]
        if texts:
            emit("assistant_message", ":text", {"text": texts, "time": t}, content="\n".join(texts),
                 status="completed" if t.get("completed") else "in_progress",
                 lineage_status="not_proven", actor_id=(message.get("model") or {}).get("id"))
        if message.get("retry"):
            r = message["retry"]
            emit("provider_retry", ":retry", r, content={"attempt": r.get("attempt"), "error": (r.get("error") or {}).get("type")},
                 status="retrying")
        if message.get("error"):
            et = (message["error"] or {}).get("type")
            emit("provider_retry", ":error", message["error"], content={"error": et, "finish": message.get("finish")},
                 status="cancelled" if et in ABORT_TYPES else "error")
        for part in message.get("content", []):
            if part.get("type") != "tool":
                continue
            call_id, state = part.get("id"), part.get("state") or {}
            if not isinstance(call_id, str) or not call_id:
                gaps.append({"code": "invalid_tool_part", "message_id": mid})
                continue
            status = state.get("status", "unknown")
            meta = state.get("metadata") or {}
            name = part.get("name")
            inputs = state.get("input") if isinstance(state.get("input"), dict) else {"raw": state.get("input")}
            tool_status = meta.get("status", status)
            if meta.get("timeout") is True and not isinstance(meta.get("exit"), int):
                tool_status = "timeout"
            if status == "error":
                et = (state.get("error") or {}).get("type")
                tool_status = "cancelled" if et in ABORT_TYPES else ("permission_rejected" if et == "permission.rejected" else "failed")
            recalled = meta.get("memory_origin") is True or name in MEMORY_TOOLS
            common = {"tool_call_id": call_id, "tool_name": name, "tool_arguments": inputs, "status": status,
                      "tool_status": tool_status, "executed": part.get("executed"),
                      "event_time": iso_millis((part.get("time") or {}).get("created")) or iso_millis((message.get("time") or {}).get("created"))}
            emit("tool_requested", f":tool:{call_id}:request", {"id": call_id, "name": name, "input": inputs, "status": status},
                 content="", **common)
            if status in ("completed", "error"):
                exit_code = meta.get("exit")
                if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                    exit_code = None
                content = state.get("content") or []
                returned = (meta.get('mcp') or {}).get('returned') or {}
                if status == 'error' and isinstance(returned.get('content'), list):
                    content = [*content, *returned['content']]
                returned_items = []
                text = "\n".join([*(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"),
                                  *refs(content, "returned", returned_items,
                                        item_host=((meta.get("host") if isinstance(meta.get("host"), str) and meta.get("host") else "controller")
                                                   if archive_host else None))])
                if status == "error":
                    err = state.get("error") or {}
                    text = (text + "\n" if text else "") + f"[tool error {err.get('type')}] {err.get('message') or err.get('data') or ''}".strip()
                from ..observations import tool_observation
                observed = tool_observation(state)
                observation = ({'tool_observation': observed} if not recalled and
                    ('tool_observation' in meta or 'mcp' in meta or observed['reported_status'] is not None) else {})
                flags = {"synthetic": True, "memory_origin": True, "lineage_status": "not_proven"} if recalled else {}
                emit("memory_recall" if recalled else "tool_result", f":tool:{call_id}:result",
                     {"part": part.get("id"), "state": state},
                     media_identity=None if recalled else returned_items,
                     content=text, exit_code=exit_code,
                     # Host-runtime tools (read/write/edit/…) report their own outcome; process tools need exit.
                     outcome_attested=status == "completed" and name not in PROCESS_TOOLS,
                     **{**common, "event_time": iso_millis((part.get("time") or {}).get("completed")) or common["event_time"]},
                     **observation,
                     **flags)
                # Code Mode's native parent owns the bounded subcall receipts.
                # They retain each inner result even when JS catches it or returns
                # only a summary. Trace's capture ACK is never task verification.
                if name == 'execute' and isinstance(meta.get('subcalls'), list):
                    if type(meta.get('subcalls_omitted')) is int and meta['subcalls_omitted'] > 0:
                        gaps.append({'code': 'codemode_subcall_receipt_limit', 'message_id': mid,
                                     'call_id': call_id, 'omitted': meta['subcalls_omitted']})
                    for sub in meta['subcalls'][:64]:
                        if not isinstance(sub, dict) or type(sub.get('index')) is not int or not isinstance(sub.get('tool'), str):
                            continue
                        observation = sub.get('outcome') if isinstance(sub.get('outcome'), dict) else {}
                        evidence = sub.get('evidence') if isinstance(sub.get('evidence'), dict) else {}
                        summary = {**observation, 'evidence': evidence, 'task_success': 'NOT_PROVEN',
                                   'semantics': 'historical_inner_tool_report_not_live_state'}
                        emit('tool_result', f":tool:{call_id}:subcall:{sub['index']}:result", sub,
                             content=json.dumps(summary, ensure_ascii=False, sort_keys=True),
                             tool_observation=summary, tool_name=sub['tool'],
                             tool_call_id=f"{call_id}:{sub['index']}", status=sub.get('status', 'unknown'),
                             tool_status=sub.get('status', 'unknown'), outcome_attested=False,
                             privacy_probe_arguments=inputs,
                             execution_identity={'parent_call_id': call_id, 'subcall_index': sub['index']},
                             event_time=iso_millis((part.get('time') or {}).get('completed')) or common['event_time'])
                # A byte-bounded result is recorded as the text the model saw; the
                # retained full body is privacy input only (sources.owner), not content.
            sup = meta.get("supervisor")
            if isinstance(sup, dict) and name in SUPERVISOR_TOOLS and (sup.get("jobID") or sup.get("shellID")) and sup.get("state"):
                sup_state = sup.get("state")
                if sup.get("waiterTimeout") is True and sup_state in ("running", "starting"):
                    sup_status = "running"
                else:
                    sup_status = {"completed": "completed", "failed": "failed", "unknown": "unknown",
                                  "cancelled": "cancelled", "killed": "cancelled", "timed_out": "timeout"}.get(sup_state, sup_state)
                ec = sup.get("exitCode")
                emit("supervisor_receipt", f":tool:{call_id}:supervisor:{sup.get('attemptID') or sup.get('shellID')}:{sup_state}",
                     {"supervisor": sup},
                     content={k: sup.get(k) for k in ("jobID", "attemptID", "shellID", "state", "exitCode", "pid", "processIdentityVerified",
                                                      "recordVerified", "waiterTimeout", "elapsedMs") if k in sup},
                     tool_call_id=call_id, tool_name=name, tool_status=sup_status,
                     exit_code=ec if isinstance(ec, int) and not isinstance(ec, bool) else None,
                     execution_identity={"job": sup.get("jobID"), "attempt": sup.get("attemptID"), "pid": sup.get("pid")},
                     outcome_attested=sup_state == "completed" and isinstance(ec, int))
    elif kind == "shell":
        call_id = message.get("shellID") or mid
        common = {"tool_call_id": call_id, "tool_name": "user_shell", "tool_arguments": {"command": message.get("command")},
                  "status": message.get("status"), "tool_status": message.get("status")}
        emit("tool_requested", ":shell:request", {"command": message.get("command"), "shellID": call_id}, content="", **common)
        if (message.get("time") or {}).get("completed") is not None:
            out = message.get("output")
            emit("tool_result", ":shell:result", message,
                 content=out if isinstance(out, str) else json.dumps(out, ensure_ascii=False) if out is not None else "",
                 exit_code=message.get("exit") if isinstance(message.get("exit"), int) else None,
                 **{**common, "event_time": iso_millis(message["time"]["completed"])})
    elif kind == "compaction":
        status = message.get("status", "completed")
        emit("native_summary", "", {"status": status, "summary": message.get("summary"), "recent": message.get("recent")},
             content=message.get("summary", "") if status == "completed" else "", status=status, synthetic=True,
             lineage_status="declared", lineage={"kind": "native_compaction", "covers": "session_prefix_before", "anchor": mid,
                                                  "reason": message.get("reason")})
    elif kind == "context-compressed":
        emit("acp_summary", "", message, content=message.get("summary") or "", status="committed", synthetic=True,
             lineage_status="declared",
             lineage={"kind": "acp_compression_marker", "scope": message.get("scope"), "reason": message.get("reason"),
                      "beforeBytes": message.get("beforeBytes"), "afterBytes": message.get("afterBytes"),
                      "blocks_source": "acp_state"})
    elif kind in ("synthetic", "system", "skill"):
        emit("synthetic_context", "", {"type": kind, "text": message.get("text")}, content=message.get("text", ""),
             synthetic=True, lineage_status="not_proven", status=kind)
    elif kind in ("idle", "agent-switched", "model-switched", "location-switched"):
        observed = {k: message[k] for k in ("type", "outcome", "agent", "model", "location", "projectID") if k in message}
        emit("projected_transition", "", observed, content=observed, status=message.get("outcome", "observed"))
    else:
        gaps.append({"code": "unknown_message_type", "message_id": mid, "type": kind})
    return records, gaps


def lineage_record(info, *, recorded_at):
    """Session-level lineage (child / fork) as an explicit record."""
    if not info.get("parentID") and not info.get("fork"):
        return None
    content = {"session": info["id"], "parent": info.get("parentID"), "fork": info.get("fork"),
               "title": info.get("title"), "agent": info.get("agent")}
    rec = {"canonical_session_id": info["id"], "parent_session_id": info.get("parentID"),
           "source_record_id": f"{info['id']}:lineage", "event_type": "session_lineage",
           "event_time": iso_millis((info.get("time") or {}).get("created")), "recorded_at": recorded_at,
           "content": content, "status": "fork" if info.get("fork") else "child",
           "lineage": {"kind": "fork" if info.get("fork") else "child", "parent": info.get("parentID") or info["fork"]["sessionID"],
                       "boundary": (info.get("fork") or {}).get("boundary")}}
    rec["source_hash"] = digest(content)
    rec["source_revision"] = rec["source_hash"]
    return rec


def tombstone_record(session_id, *, reason, targets, recorded_at, event_time):
    rec = {"canonical_session_id": session_id, "source_record_id": f"{session_id}:tombstone:{reason}",
           "event_type": "tombstone", "event_time": event_time, "recorded_at": recorded_at,
           "content": {"reason": reason, "count": len(targets)}, "tombstones": sorted(targets), "status": reason}
    rec["source_hash"] = digest([session_id, reason, sorted(targets)])
    rec["source_revision"] = rec["source_hash"]
    return rec
