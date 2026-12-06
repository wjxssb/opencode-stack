"""Capture daemon: canonical sources -> normalized evidence -> transactional outbox.

Each source keeps its cursor in the same SQLite transaction as the records it
produced, so a crash can only replay (idempotent: evidence IDs are content
addressed per revision) and never skip. Every limitation is stored as an explicit
gap. Nothing here writes to any source system.
"""
from __future__ import annotations

from datetime import datetime, timezone
import copy
import json
import logging
import os
from pathlib import Path
import time
import traceback

from . import config as C
from .canonical import SourceContext, normalize, iso_millis
from .episodes import QUIET_CLOSE_SECONDS, compose, turns
from .privacy import Redactor, PRIVATE_BLOCK
from .scope import resolve
from .sources import journals, trace as tracesrc
from .sources.opencode import (ExportError, FORK_COPY_RE, OpenCodeAPI, archive_host_for, body_hash, digest, expand_message,
                               lineage_record, tombstone_record)
from .store import Store, jdump, digest
from .coordinator import BACKOFF_GAP_REASONS, OwnerRevisionPending, OwnerUnreachable, transient_class

log = logging.getLogger("engmem.capture")
KNOWN_WINDOW = 800


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def millis(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)


def stale_gap_resolutions(store, epoch_id, legacy, listed):
    """gap_id -> reason for every open owner gap row that describes nothing capture can still act on.

    admission_current: the session is CURRENT in this epoch. legacy_before_epoch: never captured and settled as
    pre-epoch (``legacy``). session_untracked: never captured and absent from the owner's listing (``listed``; None
    when the listing failed, then nothing is untracked). scope_directory_absent: not CURRENT and the session's
    directory does not exist on this host. Everything else stays open (Capture.reconcile_gaps; ops/resolve_stale_gaps.py).
    """
    resolutions = {}
    for gap_id, stream in store.q("SELECT gap_id,stream_id FROM gaps WHERE state='open' AND stream_id LIKE 'owner:%'"):
        sid = stream.split(':', 1)[1]
        admission = store.admission(sid); session = store.session(sid)
        directory = session.get('directory') if session else (listed or {}).get(sid)
        if admission is not None and admission.get('state') == 'CURRENT' and admission.get('trust_epoch_id') == epoch_id:
            reason = 'admission_current'
        elif admission is None and session is None and sid in legacy:
            reason = 'legacy_before_epoch'
        elif admission is None and session is None and listed is not None and sid not in listed:
            reason = 'session_untracked'
        elif ((admission is None or admission.get('state') in ('GAP', 'QUARANTINED'))
              and isinstance(directory, str) and directory and not os.path.isdir(directory)):
            reason = 'scope_directory_absent'
        else:
            continue
        resolutions[gap_id] = reason
    return resolutions


class Capture:
    def __init__(self, cfg, store: Store, api: OpenCodeAPI | None, redactor: Redactor):
        self.cfg, self.store, self.api, self.redactor = cfg, store, api, redactor
        # Hash references name the capturing server's absolute archive (GET /api/info, fetched once per client).
        self.media_archive = getattr(api, "media_archive", None)
        if 'remote_owner' in cfg['opencode'] and not cfg.get('trusted_memory_epoch'):
            raise ValueError('remote_owner_qualified_epoch_required')
        store.bind_privacy_namespace(cfg['hindsight']['service_instance_id'],cfg['hindsight'].get('privacy_epoch'))
        self.cap = cfg["capture"]
        self.directories = [str(Path(d)) for d in self.cap["directories"]]
        self._scopes = {}
        self.stats = {"cycles": 0, "errors": 0, "last_cycle_ms": None, "last_error": None, "sessions_synced": 0,
                      "records_inserted": 0, "trace_events_read": 0}
        self._last_reconcile = 0.0
        self._trace_ws = None
        self._fork_alias = {}
        self.progress = None
        self.coordinator = None
        self.skill_ledger = None
        self._skill_invalidation_cursor = None
        # Pre-T0 sessions classified legacy stay quarantined for the epoch; they
        # leave the per-cycle scan so its latency tracks post-T0 sessions only.
        self._legacy_settled = set()
        # Scope-gap circuit breaker (memory audit 2026-10-18 Phase 2): a session whose owner scope keeps coming back
        # unavailable cannot be admitted, yet each cycle re-probed it over the owner link. It now waits a bounded
        # exponential backoff (DEFERRED_SCOPE_GAP) unless the session shows activity, then is probed again
        # (RETRY_PROBE); a probe that establishes scope clears it (RECOVERED). Admission is unchanged: a deferred
        # session simply keeps its current (non-admitting) state.
        self._scope_gaps = {}
        # The same breaker for an owner that keeps refusing one unchanged session with the same transient reason
        # (2026-10-30: 503 refusals of one idle session every ~3 s for six days): after owner_transient_backoff.after
        # identical refusals the session waits a bounded exponential backoff until it changes or the wait ends.
        # Nothing is withdrawn; its prior admission stays, as for every OwnerUnreachable.
        self._owner_transient = {}
        self._listing, self._listing_at, self._listing_watermark = None, 0.0, None
        if cfg.get('trusted_memory_epoch'):
            from .coordinator import Coordinator, configured_owner_reader
            reader=configured_owner_reader(cfg)
            self.coordinator=Coordinator(cfg,store,reader,redactor)
            self.coordinator.media_archive=self.media_archive
            if cfg.get('sop',{}).get('enabled'):
                from .skills.ledger import SkillLedger, Policy
                self.skill_ledger=SkillLedger(cfg['sop']['ledger_path'],store,
                    policy=Policy(**cfg['sop'].get('validation_policy',{})))

    # ----------------------------------------------------------------- helpers
    def scope_for(self, directory, trust_domain="host"):
        if 'remote_owner' in self.cfg['opencode']:
            raise ValueError('remote_owner_scope_requires_session')
        key = (directory, trust_domain)
        hit = self._scopes.get(key)
        if hit and time.time() - hit[1] < 600:
            return hit[0]
        s = resolve(self.cfg["account_id"], directory, trust_domain)
        self._scopes[key] = (s, time.time())
        return s

    def ctx(self, source, scope, stream=""):
        redactor = getattr(self, '_session_redactor', self.redactor) if source == 'opencode_projection' else self.redactor
        return SourceContext(source, scope, redactor, stream)

    def floor_ms(self):
        return int((time.time() - self.cap["backfill_days"] * 86400) * 1000)

    def _identifier(self):
        """As Coordinator._identifier: one per process, so a file is hashed once per version."""
        if self.cap.get("media_identity", True) is not True:
            return None
        found = self.__dict__.get("_media_identity")
        if found is None:
            from .media_identity import Identifier
            found = self._media_identity = Identifier(self.media_archive)
        return found

    def _normalize_all(self, raws, ctx, gaps):
        out = []
        for raw in raws:
            try:
                out.append(normalize(raw, ctx))
            except Exception as exc:
                # A gap followed by cursor advancement is still data loss.
                raise ExportError("normalize_rejected:" + type(exc).__name__) from None
        return out

    @staticmethod
    def _exclude_raw(raw, reason):
        raw = copy.deepcopy(raw)
        raw.pop("media_identity", None)  # an excluded record names no file
        raw["privacy_exclusion"] = reason
        # Privacy decisions change immutable normalized payloads, and therefore
        # require a distinct revision even when the source body is unchanged.
        raw["source_revision"] = digest({k: v for k, v in raw.items() if k not in ("recorded_at", "source_revision")})
        return raw

    def _privacy_preflight(self, info, visited=()):
        """Prove the current visible projection's privacy boundary before writes.

        This does not prove deleted history or hidden/compacted origins. Such
        recovery remains a promotion gate, not a claim of complete capture.
        Any private marker taints the whole session, including future echoes.
        """
        sid = info["id"]
        if sid in visited or len(visited) >= 8:
            raise ExportError("privacy_parent_cycle_or_depth_limit")
        private, cursor = False, None
        parents = {info.get("parentID"), (info.get("fork") or {}).get("sessionID")} - {None, ''}
        for parent in parents:
            if not isinstance(parent, str):
                raise ExportError('privacy_parent_identity_unproven')
            origin = copy.deepcopy(self.api.session(parent))
            if ((origin.get("location") or {}).get("directory") != (info.get("location") or {}).get("directory")
                    or origin.get("projectID") != info.get("projectID")):
                raise ExportError("privacy_parent_scope_unproven")
            private |= self._privacy_preflight(origin, (*visited, sid))
        for _ in range(100):
            page = self.api.messages_page(sid, cursor=cursor, order="asc")
            for m in page.get("data", []):
                self._session_redactor.learn(m)
                if m.get("sessionID") not in (None, sid):
                    raise ExportError("privacy_foreign_owner_unproven")
                if m.get("type") == "user":
                    text = m.get("text") or ""
                    private |= bool(self.redactor.private_message(text) or PRIVATE_BLOCK.search(text))
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor:
                current = self._check_source_binding(info)
                if (current.get("time") or {}).get("updated") != (info.get("time") or {}).get("updated"):
                    raise ExportError("privacy_projection_changed_during_preflight")
                self._privacy_fences.append(copy.deepcopy(info))
                return private
        raise ExportError("privacy_projection_page_limit")

    def _check_privacy_fences(self):
        for info in self._privacy_fences:
            self._check_source_binding(info)

    def _journal_privacy(self, raws):
        out = []
        for raw in raws:
            session = self.store.session(raw.get("canonical_session_id"))
            privacy = (session or {}).get("info", {}).get("capture_privacy") or {}
            # Journal ownership alone does not prove the conversation was public.
            if not session or not session.get("backfill_done") or not privacy.get("checked"):
                raw = self._exclude_raw(raw, "journal_privacy_origin_unproven")
            elif privacy.get("private"):
                raw = self._exclude_raw(raw, "private_conversation_lineage")
            out.append(raw)
        return out

    # ---------------------------------------------------------------- opencode
    LISTING_PAGE = 50
    LISTING_MARGIN_MS = 5000

    def _owner_listing(self):
        """All owner sessions, re-listed in full every full_resync_seconds.

        Between full listings only the newest-updated pages are read, down to the
        previous watermark (the listing is ordered by last update), so an owner
        with thousands of sessions is not re-listed on every sub-second cycle.
        Deletions are picked up by the next full listing and by stored sessions.
        """
        now = time.monotonic()
        if (getattr(self, '_listing', None) is None
                or now - self._listing_at >= self.cap.get('full_resync_seconds', 30)):
            listing = self.api.sessions()
            self._listing = {i['id']: i for i in listing}
            self._listing_at = now
        else:
            floor = self._listing_watermark - self.LISTING_MARGIN_MS
            cursor = None
            for _ in range(200):
                page = self.api.get('/api/session', {'limit': self.LISTING_PAGE, 'order': None if cursor else 'desc',
                                                      'cursor': cursor})
                items = page.get('data', [])
                for info in items:
                    self._listing[info['id']] = info
                cursor = (page.get('cursor') or {}).get('next')
                oldest = min((millis((i.get('time') or {}).get('updated')) or 0 for i in items), default=0)
                if not cursor or oldest < floor:
                    break
            else:
                raise ExportError('session_listing_page_limit')
        self._listing_watermark = max((millis((i.get('time') or {}).get('updated')) or 0
                                       for i in self._listing.values()), default=0)
        return list(self._listing.values())

    def sessions(self):
        seen, out = set(), []
        if self.coordinator and self.cap.get('native_owner_dynamic_scopes') is True:
            # Listing is discovery only. Coordinator requires each actual owner
            # journal, scope revision, epoch, lineage and privacy before capture.
            return self._owner_listing()
        for d in self.directories:
            for info in self.api.sessions(directory=d):
                if info["id"] not in seen and (info.get("location") or {}).get("directory") == d:
                    seen.add(info["id"])
                    out.append(info)
        return out

    def fork_aliases(self, info):
        """Map body hash -> parent message id for the copied prefix (bounded)."""
        sid = info["id"]
        key = (sid, digest(info.get("fork")), (info.get("location") or {}).get("directory"), info.get("projectID"))
        if key in self._fork_alias:
            return self._fork_alias[key]
        parent = info["fork"]["sessionID"]
        boundary = (info["fork"].get("boundary") or {}).get("messageID")
        aliases, cursor, found = {}, None, False
        try:
            origin = self.api.session(parent)
            if (not boundary or (origin.get("location") or {}).get("directory") != (info.get("location") or {}).get("directory")
                    or origin.get("projectID") != info.get("projectID")):
                return None, parent, False
            for _ in range(100):
                page = self.api.messages_page(parent, cursor=cursor, order="asc")
                for m in page.get("data", []):
                    if m["id"] == boundary:
                        found = True
                        if (info["fork"].get("boundary") or {}).get("type") == "before":
                            break
                    aliases.setdefault(body_hash(m), set()).add(m["id"])
                    if found:
                        break
                if found:
                    break
                cursor = (page.get("cursor") or {}).get("next")
                if not cursor:
                    break
        except ExportError:
            aliases = None
        aliases = {h: next(iter(ids)) for h, ids in (aliases or {}).items() if len(ids) == 1} if found else None
        if found:
            self._fork_alias[key] = (aliases, parent, found)
        return aliases, parent, found

    def _check_source_binding(self, original):
        current = self.api.session(original["id"])
        fields = lambda v: (v.get("id"), v.get("projectID"), (v.get("location") or {}).get("directory"),
                            v.get("parentID"), v.get("fork"), (v.get("time") or {}).get("updated"))
        if fields(current) != fields(original):
            raise ExportError("session_scope_changed_during_capture")
        return current

    def _process_messages(self, info, msgs, ctx, recorded_at, gaps, lineage):
        raws = []
        for m in msgs:
            mid = m.get("id", "")
            if info.get("fork") and FORK_COPY_RE.match(mid):
                aliases, parent, _ = self.fork_aliases(info)
                target = (aliases or {}).get(body_hash(m))
                if target:
                    lineage.append((f"opencode:{info['id']}:{mid}", f"opencode:{parent}:{target}", "fork_copy",
                                    {"proof": "deterministic_copy_id+identical_body_hash+parent_prefix"}))
                else:
                    gaps.append({"code": "fork_copy_unmatched", "message_id": mid, "parent": parent})
                continue
            r, g = expand_message(m, info, recorded_at=recorded_at, archive_host=archive_host_for(ctx.scope),
                                  media_archive=self.media_archive, identify=self._identifier())
            if (info.get("capture_privacy") or {}).get("private"):
                r = [self._exclude_raw(x, "private_conversation_lineage") for x in r]
            raws.extend(r)
            gaps.extend(g)
        return self._normalize_all(raws, ctx, gaps)

    def sync_session(self, info):
        if self.coordinator:
            directory=(info.get('location') or {}).get('directory')
            if directory not in self.directories and self.cap.get('native_owner_dynamic_scopes') is not True:
                raise ExportError('capture_directory_not_qualified')
            result=self.coordinator.sync(info['id'],directory)
            self.stats['records_inserted']+=result.get('inserted',0)
            self.stats['sessions_synced']+=1
            return result['state']
        info = copy.deepcopy(info)
        self._check_source_binding(info)
        sid = info["id"]
        directory = (info.get("location") or {}).get("directory")
        upd = millis((info.get("time") or {}).get("updated"))
        known = self.store.session(sid)
        if not known and (upd or 0) < self.floor_ms():
            return "outside_window"
        scope = self.scope_for(directory)
        self._session_redactor = self.redactor.scoped()
        self._privacy_fences = []
        private = self._privacy_preflight(info)
        previous_privacy = ((known or {}).get("info") or {}).get("capture_privacy") or {}
        if known and (previous_privacy.get("policy") != self.redactor.policy_version
                      or previous_privacy.get("private") != private):
            raise ExportError("privacy_policy_or_lineage_changed_requires_quarantined_rebuild")
        if known and known["captured_updated"] == upd and known["backfill_done"] and not known["deleted_at"]:
            return "unchanged"
        info["capture_privacy"] = {"checked": True, "private": private, "policy": self.redactor.policy_version,
                                   "coverage": "current_visible_projection_and_verified_ancestors"}
        safe_info = self.redactor.value(info)
        if private:
            safe_info["title"] = "[PRIVATE SESSION]"
        ctx = self.ctx("opencode_projection", scope, f"opencode:{sid}")
        stream = f"opencode:{sid}"
        recorded_at = now_iso()
        known_msgs = dict((known or {}).get("known_messages") or {})
        inserted = 0
        earliest_new = None
        # Session lineage record (child / fork) once per revision.
        lin = lineage_record(info, recorded_at=recorded_at)
        if lin:
            if private:
                lin = self._exclude_raw(lin, "private_conversation_lineage")
            with self.store.tx() as db:
                recs = self._normalize_all([lin], ctx, [])
                res = self.store.put_records(db, stream, recs)
                parent = info.get("parentID") or info["fork"]["sessionID"]
                self.store.add_lineage(db, f"session:{sid}", f"session:{parent}", "fork" if info.get("fork") else "child",
                                       {"boundary": (info.get("fork") or {}).get("boundary"), "agent": info.get("agent")})
                inserted += res["inserted"]
        backfill_done = bool(known and known["backfill_done"])
        cursor = (known or {}).get("backfill_cursor")
        if not backfill_done:
            for _ in range(self.cap["backfill_pages_per_cycle"]):
                page = self.api.messages_page(sid, cursor=cursor, order="asc")
                msgs = page.get("data", [])
                gaps, lineage = [], []
                recs = self._process_messages(info, msgs, ctx, recorded_at, gaps, lineage)
                for m in msgs:
                    known_msgs[m["id"]] = [body_hash(m), millis((m.get("time") or {}).get("created"))]
                nxt = (page.get("cursor") or {}).get("next")
                self._check_privacy_fences()
                with self.store.tx() as db:
                    res = self.store.put_records(db, stream, recs, {"backfill_cursor": nxt})
                    for g in gaps:
                        self.store.add_gap(db, stream, g)
                    for c, p, k, d in lineage:
                        self.store.add_lineage(db, c, p, k, d)
                    self.store.upsert_session(db, sid, scope_key_=_sk(scope), directory=directory, info=safe_info,
                                              known_messages=_prune(known_msgs), backfill_cursor=nxt or "",
                                              backfill_done=not nxt)
                inserted += res["inserted"]
                if res["inserted"]:
                    earliest_new = _min_time(earliest_new, recs)
                cursor = nxt
                if not nxt:
                    backfill_done = True
                    break
            if not backfill_done:
                self.stats["records_inserted"] += inserted
                return "backfilling"
        # Tail pass: re-read newest pages until a page is fully known and unchanged.
        cursor, window, oldest = None, set(), None
        all_recs, gaps, lineage, pages = [], [], [], 0
        for _ in range(50):
            page = self.api.messages_page(sid, cursor=cursor, order="desc")
            msgs = page.get("data", [])
            pages += 1
            changed = []
            for m in msgs:
                window.add(m["id"])
                created = millis((m.get("time") or {}).get("created"))
                oldest = created if oldest is None else min(oldest, created or oldest)
                h = body_hash(m)
                if (known_msgs.get(m["id"]) or [None])[0] != h:
                    changed.append(m)
                    known_msgs[m["id"]] = [h, created]
            all_recs += self._process_messages(info, changed, ctx, recorded_at, gaps, lineage)
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor or (msgs and not changed):
                break
        # Messages we knew inside the re-read window that disappeared were removed (revert / delete).
        vanished = [mid for mid, (h, created) in known_msgs.items()
                    if mid not in window and oldest is not None and created is not None and created >= oldest]
        tomb = []
        if vanished:
            targets = [r[0] for r in self.store.q(
                "SELECT evidence_id FROM evidence WHERE session_id=? AND source_system='opencode_projection' AND (" +
                " OR ".join("source_record_id=? OR source_record_id LIKE ?" for _ in vanished) + ")",
                (sid, *[x for mid in vanished for x in (mid, mid + ":%")]))]
            if targets:
                tomb = self._normalize_all([tombstone_record(sid, reason="message_removed", targets=targets,
                                                             recorded_at=recorded_at, event_time=recorded_at)], ctx, gaps)
            for mid in vanished:
                known_msgs.pop(mid, None)
        self._check_privacy_fences()
        with self.store.tx() as db:
            res = self.store.put_records(db, stream, all_recs + tomb, {"tail_pages": pages})
            for g in gaps:
                self.store.add_gap(db, stream, g)
            for c, p, k, d in lineage:
                self.store.add_lineage(db, c, p, k, d)
            self.store.upsert_session(db, sid, scope_key_=_sk(scope), directory=directory, info=safe_info,
                                      captured_updated=upd, known_messages=_prune(known_msgs), backfill_done=True)
        inserted += res["inserted"]
        if res["inserted"]:
            earliest_new = _min_time(earliest_new, all_recs + tomb)
        self.stats["records_inserted"] += inserted
        if earliest_new or tomb:
            self.compose_session(sid, scope, safe_info, since=earliest_new)
        return "synced"

    def reconcile_deletions(self):
        deleted = 0
        for row in self.store.live_sessions():
            try:
                self.api.session(row["session_id"])
            except ExportError as exc:
                if str(exc) == "http_status_404":
                    self.delete_session(row["session_id"], row["directory"], "session_deleted")
                    deleted += 1
        return deleted

    def reconcile_gaps(self, listed, created=None, t0=None):
        """Resolve open gap rows that describe nothing capture can still act on, so the open count means open work.

        2026-10-24: 378 open owner_scope_unavailable rows, every one shown as an open capture gap by the status tool.
        373 named sessions with neither an admission nor a sessions row (listed before the epoch's T0 or never
        captured since the first post-T0 listings), the rest sessions whose directory no longer exists on this host
        (deb-era /home/debian, deleted scratch directories). Admission rows do not change here: a GAP session stays
        denied; only its gap row stops being open. ``listed`` maps the owner's listed session ids to their directory
        (None when the listing failed: nothing is called untracked); ``created``/``t0`` identify pre-epoch sessions.
        """
        epoch_id=self.coordinator.epoch['epoch_id'] if self.coordinator else None
        legacy=set(getattr(self,'_legacy_settled',()))
        for sid,at in (created or {}).items():
            if isinstance(at,int) and isinstance(t0,int) and at<t0:legacy.add(sid)
        resolutions=stale_gap_resolutions(self.store,epoch_id,legacy,listed)
        if resolutions:
            with self.store.tx() as db:
                for gap_id,reason in resolutions.items():
                    self.store.resolve_gap(db,gap_id,{'reason':reason,'epoch_id':epoch_id,'by':'capture_reconcile'})
        counts={}
        for reason in resolutions.values():counts[reason]=counts.get(reason,0)+1
        return counts

    def delete_session(self, sid, directory, reason):
        scope = self.scope_for(directory)
        ctx = self.ctx("opencode_projection", scope)
        targets = [r[0] for r in self.store.q("SELECT evidence_id FROM evidence WHERE session_id=? AND evidence_class<>'TOMBSTONE'", (sid,))]
        recorded = now_iso()
        recs = self._normalize_all([tombstone_record(sid, reason=reason, targets=targets, recorded_at=recorded,
                                                     event_time=recorded)], ctx, [])
        with self.store.tx() as db:
            self.store.put_records(db, f"opencode:{sid}", recs)
            self.store.add_tombstone(db, f"session:{sid}", recs[0]["evidence_id"] if recs else None, reason)
            db.execute("UPDATE sessions SET deleted_at=? WHERE session_id=?", (time.time(), sid))
            for ep in db.execute("SELECT episode_id FROM episodes WHERE session_id=? AND status<>'deleted'", (sid,)).fetchall():
                db.execute("UPDATE episodes SET status='deleted', updated_at=? WHERE episode_id=?", (time.time(), ep[0]))
                for lane, doc in (("episodes", ep[0]), ("claims", ep[0] + ":claim")):
                    self.store.enqueue(db, lane, "delete", doc, {"document_id": doc, "reason": reason,
                                                                 "scope": {k: scope.as_dict()[k] for k in ("account_id", "project_id", "trust_domain")}})

    # ---------------------------------------------------------------- episodes
    def compose_session(self, sid, scope, info, since=None):
        q = "SELECT record_json FROM evidence WHERE session_id=?"
        args = [sid]
        if since:
            prior = self.store.q("SELECT max(event_time) FROM evidence WHERE session_id=? AND event_type='projected_transition' "
                                 "AND event_time<? AND record_json LIKE '%\"type\":\"idle\"%'", (sid, since))
            if prior and prior[0][0]:
                q += " AND event_time>?"
                args.append(prior[0][0])
        recs = [json.loads(r[0]) for r in self.store.q(q, args)]
        dead = self.store.tombstoned([r["evidence_id"] for r in recs]) | ({r["evidence_id"] for r in recs} if self.store.tombstoned([f"session:{sid}"]) else set())
        recs = [r for r in recs if r["evidence_id"] not in dead and r["evidence_class"] != "TOMBSTONE"]
        closed, open_turn = turns(recs)
        if open_turn:
            last = max((r.get("event_time") or "") for r in open_turn)
            try:
                quiet = (time.time() - datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp()) > QUIET_CLOSE_SECONDS
            except ValueError:
                quiet = False
            if quiet:
                closed.append({"records": open_turn, "closing": open_turn[-1], "outcome": "incomplete"})
        with self.store.tx() as db:
            for t in closed:
                ep = compose(self.redactor.value(info), self.redactor.text(scope.project_label), t)
                ep["episode_id"] = "ep_" + digest([sid, t["records"][0]["source_record_id"]])[:32]
                if not self.store.upsert_episode(db, ep):
                    continue
                if not ep["deliverable"]:
                    continue
                meta = {"episode_id": ep["episode_id"], "session_id": sid, "revision": ep["revision"],
                        "scope": scope.as_dict(), "project_label": scope.project_label, "outcome": ep["outcome"]}
                self.store.enqueue(db, "episodes", "retain", ep["episode_id"],
                                   {"text": ep["doc"]["text"], "timestamp": ep["event_time"], "metadata": meta,
                                    "member_ids": ep["member_ids"]})
                if ep["doc"].get("claims"):
                    self.store.enqueue(db, "claims", "retain", ep["episode_id"] + ":claim",
                                       {"text": ep["doc"]["claims"]["text"], "timestamp": ep["event_time"],
                                        "metadata": {**meta, "lane": "claims"}, "member_ids": ep["doc"]["claims"]["member_ids"]})

    # ------------------------------------------------------------------- trace
    def trace_cycle(self):
        if self._trace_ws is None:
            self._trace_ws = tracesrc.TraceWorkspace.discover(self.cap["trace_root"], self.directories)
        for ws in self._trace_ws:
            stream = f"trace:{ws.workspace_id}"
            cursor, state = self.store.stream(stream)
            mt = ws.events_mtime()
            if cursor and cursor.get("dir_mtime") == mt:
                continue
            water = (cursor or {}).get("file_mtime_ns") or self.floor_ms() * 1_000_000
            scope = self.scope_for(ws.workspace_path)
            ctx = self.ctx("trace_canonical", scope, stream)
            entries = []
            try:
                for e in os.scandir(ws.dir / "events"):
                    if e.name.startswith("evt_") and e.name.endswith(".json"):
                        m = e.stat().st_mtime_ns
                        if m >= water - 120_000_000_000:
                            entries.append((m, e.name))
            except OSError as exc:
                with self.store.tx() as db:
                    self.store.add_gap(db, stream, {"code": "trace_unreadable", "error": type(exc).__name__})
                continue
            entries.sort()
            recorded = now_iso()
            for i in range(0, len(entries), 2000):
                chunk = entries[i:i + 2000]
                raws, gaps = [], []
                for _, name in chunk:
                    try:
                        ev = ws.read(name)
                        payload = ws.small_payload(ev) if ev.get("type") in ("trace.capture_gap", "observer_drop", "recovery_gap") else None
                        raw, gap = tracesrc.expand_event(ev, recorded_at=recorded, payload=payload)
                    except (OSError, ValueError) as exc:
                        with self.store.tx() as db:
                            self.store.add_gap(db, stream, {"code": "trace_event_unreadable", "ref": name[:-5], "error": type(exc).__name__})
                        raise ExportError("trace_integrity_or_read_failure_cursor_not_advanced") from None
                    if raw:
                        raws.append(raw)
                    if gap:
                        gaps.append(gap)
                recs = self._normalize_all(self._journal_privacy(raws), ctx, gaps)
                new_water = chunk[-1][0]
                with self.store.tx() as db:
                    self.store.put_records(db, stream, recs)
                    for g in gaps:
                        self.store.add_gap(db, stream, g)
                    last = i + 2000 >= len(entries)
                    self.store.set_stream(db, stream, {"file_mtime_ns": max(water, new_water),
                                                       "dir_mtime": mt if last else None}, {"workspace": ws.workspace_path},
                                          "sparse")
                self.stats["trace_events_read"] += len(chunk)
                for r in recs:
                    if r["event_type"] == "trace_lifecycle" and (r.get("content") or {}).get("lifecycle") == "session.deleted":
                        s = self.store.session(r["canonical_session_id"])
                        if s and not s["deleted_at"]:
                            self.delete_session(r["canonical_session_id"], s["directory"], "trace_observed_session_deleted")
            if not entries:
                with self.store.tx() as db:
                    self.store.set_stream(db, stream, {"file_mtime_ns": water, "dir_mtime": mt}, {"workspace": ws.workspace_path}, "sparse")

    # -------------------------------------------------------------- supervisor
    def supervisor_cycle(self):
        stream = "supervisor:jobs"
        jobs = journals.supervisor_jobs(self.cfg["opencode"]["db"])
        cursor, _ = self.store.stream(stream)
        newest = max((u for _, _, u in jobs), default=0)
        if cursor and cursor.get("max_updated") == newest and cursor.get("count") == len(jobs):
            return
        recorded = now_iso()
        with self.store.tx() as db:
            for key, job, _ in jobs:
                d = ((job.get("owner") or {}).get("location") or {}).get("directory")
                if d not in self.directories:
                    continue
                raws, gaps = journals.expand_supervisor_job(key, job, recorded_at=recorded)
                recs = self._normalize_all(self._journal_privacy(raws), self.ctx("supervisor_journal", self.scope_for(d), stream), gaps)
                self.store.put_records(db, stream, recs)
                for g in gaps:
                    self.store.add_gap(db, stream, g)
            self.store.set_stream(db, stream, {"max_updated": newest, "count": len(jobs)}, {}, "projection")

    # --------------------------------------------------------------------- cwk
    def cwk_cycle(self):
        stream = "cwk:ledger"
        cursor, _ = self.store.stream(stream)
        after = (cursor or {}).get("seq", 0)
        rows, high = journals.cwk_events(self.cap["cwk_ledger"], after, floor_ms=self.floor_ms())
        if not rows:
            return
        scope = self.scope_for(str(Path(self.cap["cwk_ledger"]).parent), "protected")
        recorded = now_iso()
        raws = [r for r in (journals.expand_cwk_event(*row, recorded_at=recorded) for row in rows) if r]
        gaps = []
        recs = self._normalize_all(self._journal_privacy(raws), self.ctx("cwk_ledger", scope, stream), gaps)
        with self.store.tx() as db:
            self.store.put_records(db, stream, recs)
            for g in gaps:
                self.store.add_gap(db, stream, g)
            self.store.set_stream(db, stream, {"seq": rows[-1][0], "ledger_high": high}, {}, "sparse")

    # --------------------------------------------------------------------- acp
    def session_of_message(self, mid):
        row = self.store.q("SELECT DISTINCT session_id FROM evidence WHERE source_system='opencode_projection' AND "
                           "(source_record_id=? OR (source_record_id>=? AND source_record_id<?)) LIMIT 2",
                           (mid, mid + ":", mid + ";"))
        return row[0][0] if len(row) == 1 else None

    def acp_cycle(self):
        for scope_name, identity, path, mtime in journals.acp_states(self.cfg["opencode"]["acp_root"]):
            stream = f"acp:{scope_name}:{identity}"
            cursor, _ = self.store.stream(stream)
            if cursor and cursor.get("mtime") == mtime:
                continue
            try:
                env, state = journals.read_acp_state(path)
            except (OSError, ValueError) as exc:
                with self.store.tx() as db:
                    self.store.add_gap(db, stream, {"code": "acp_state_unreadable", "error": type(exc).__name__})
                continue
            raws, gaps = journals.expand_acp_blocks(scope_name, identity, env, state, self.session_of_message,
                                                    recorded_at=now_iso())
            by_session = {}
            for raw in raws:
                by_session.setdefault(raw["canonical_session_id"], []).append(raw)
            with self.store.tx() as db:
                for sid, items in by_session.items():
                    s = self.store.session(sid)
                    if not s:
                        continue
                    ctx = self.ctx("acp_state", self.scope_for(s["directory"]), stream)
                    recs = self._normalize_all(self._journal_privacy(items), ctx, gaps)
                    # Resolve derived_from refs to captured evidence IDs.
                    for rec in recs:
                        resolved = []
                        for ref in rec.get("derived_from_refs") or []:
                            _, _, mid = ref.split(":", 2)
                            resolved += [r[0] for r in db.execute(
                                "SELECT evidence_id FROM evidence WHERE source_system='opencode_projection' AND session_id=? "
                                "AND (source_record_id=? OR (source_record_id>=? AND source_record_id<?))",
                                (sid, mid, mid + ":", mid + ";")).fetchall()]
                        for parent in resolved:
                            self.store.add_lineage(db, rec["evidence_id"], parent, "acp_compressed",
                                                   {"block": rec["lineage"].get("block")})
                    self.store.put_records(db, stream, recs)
                for g in gaps:
                    self.store.add_gap(db, stream, g)
                # Unresolved source IDs must be retried after projection catchup.
                if not gaps:
                    self.store.set_stream(db, stream, {"mtime": mtime, "revision": state.get("revision")}, {}, "projection")

    # ------------------------------------------------------------------- cycle
    def stopping(self):
        """Whether the process was asked to stop (cli sets ``stop_event``): a cycle then ends at its next session."""
        event = getattr(self, 'stop_event', None)
        return event is not None and event.is_set()

    def cycle(self):
        if self.coordinator:
            self.coordinator._cycle_scopes={}
            try:return self._owner_cycle()
            finally:self.coordinator._cycle_scopes=None
        start = time.monotonic()
        result = {"sessions": {}, "errors": []}
        try:
            infos = self.sessions()
        except ExportError as exc:
            result["errors"].append({"source": "opencode", "error": str(exc)})
            infos = []
        for n, info in enumerate(sorted(infos, key=lambda i: millis((i.get("time") or {}).get("updated")) or 0, reverse=True)):
            if self.progress and n % 10 == 0:
                self.progress()
            try:
                state = self.sync_session(info)
                result["sessions"][state] = result["sessions"].get(state, 0) + 1
            except Exception as exc:
                self.stats["errors"] += 1
                result["errors"].append({"source": "opencode", "session": info["id"], "error": type(exc).__name__,
                                         "detail": str(exc)[:200]})
                log.warning(json.dumps({"event": "session_sync_failed", "session": info["id"], "error": type(exc).__name__,
                                        "trace": traceback.format_exc(limit=3)[-600:]}))
        for name, enabled, fn in (("trace", self.cap["trace_enabled"], self.trace_cycle),
                                  ("supervisor", self.cap["supervisor_enabled"], self.supervisor_cycle),
                                  ("cwk", self.cap["cwk_enabled"], self.cwk_cycle),
                                  ("acp", self.cap["acp_enabled"], self.acp_cycle)):
            if not enabled:
                continue
            try:
                fn()
            except Exception as exc:
                self.stats["errors"] += 1
                result["errors"].append({"source": name, "error": type(exc).__name__, "detail": str(exc)[:200]})
                log.warning(json.dumps({"event": "source_cycle_failed", "source": name, "error": type(exc).__name__,
                                        "trace": traceback.format_exc(limit=3)[-600:]}))
        if time.time() - self._last_reconcile > self.cap["reconcile_seconds"]:
            try:
                result["deleted_sessions"] = self.reconcile_deletions()
                self._quiet_close()
            except Exception as exc:
                result["errors"].append({"source": "reconcile", "error": type(exc).__name__})
            self._last_reconcile = time.time()
        self.stats["cycles"] += 1
        self.stats["last_cycle_ms"] = round((time.monotonic() - start) * 1000, 1)
        self.stats["last_cycle_at"] = now_iso()
        self.stats["last_result"] = result
        if result["errors"]:
            self.stats["last_error"] = result["errors"][-1]
        return result

    def _owner_cycle(self):
        start=time.monotonic();result={'sessions':{},'errors':[]};listing_ok=True
        try:infos=self.sessions()
        except Exception as exc:
            infos=[];listing_ok=False;result['errors'].append({'source':'owner_listing','error':type(exc).__name__})
        listed=time.monotonic();slowest=0.0;paths=self.stats.setdefault('capture_paths',{})
        for path in ('unchanged','replayed','periodic_deferred','legacy_quarantined','denial_unchanged','raced'):paths.setdefault(path,0)
        # Stored sessions remain enumerated after source deletion. Their owner
        # journal, rather than a missing API projection, attests the tombstone.
        sessions={i['id']:(i.get('location') or {}).get('directory') for i in infos}
        sessions.update({r['session_id']:r['directory'] for r in self.store.live_sessions()
                         if r['session_id'] not in sessions})
        updated={i['id']:millis((i.get('time') or {}).get('updated')) or 0 for i in infos}
        created={i['id']:millis((i.get('time') or {}).get('created')) for i in infos}
        t0=self.coordinator.epoch['t0_unix_ms']
        planned={};settled=0
        prefetch=getattr(self.coordinator,'prefetch_probes',None)
        if prefetch and getattr(self.coordinator.reader,'remote',False):
            prefetch([sid for sid in sessions if sid not in self._legacy_settled])
        for sid,directory in sessions.items():
            if directory not in self.directories and self.cap.get('native_owner_dynamic_scopes') is not True:continue
            if sid in self._legacy_settled:
                settled+=1;continue
            # The owner journals a session that existed before this epoch's T0 as
            # legacy, so it can never be admitted here. Settle it from the
            # listing instead of transferring its whole history from the owner.
            if (getattr(self.coordinator.reader,'remote',False) and isinstance(created.get(sid),int)
                    and created[sid]<t0):
                self._legacy_settled.add(sid);settled+=1;continue
            try:planned[sid]=self.coordinator.capture_schedule(sid,directory)
            except Exception:planned[sid]={'priority':'urgent','last_replay_at':None}
        gaps=self.__dict__.setdefault('_scope_gaps',{})
        backoff=(getattr(self,'cap',None) or {}).get('scope_gap_backoff') or {}
        initial_s,max_s=float(backoff.get('initial_s',120)),float(backoff.get('max_s',3600))
        held_transient=self.__dict__.setdefault('_owner_transient',{})
        transient_backoff=(getattr(self,'cap',None) or {}).get('owner_transient_backoff') or {}
        t_after=int(transient_backoff.get('after',5))
        t_initial,t_max=float(transient_backoff.get('initial_s',30)),float(transient_backoff.get('max_s',600))
        now_wall=time.time();deferred_gaps=deferred_transient=0
        for sid in list(planned):
            held=held_transient.get(sid)
            if held is not None and held.get('next_at') is not None:
                if updated.get(sid,0)==held['updated'] and now_wall<held['next_at']:
                    del planned[sid];deferred_transient+=1;continue
            gap=gaps.get(sid)
            if gap is None:continue
            if updated.get(sid,0)!=gap['updated'] or now_wall>=gap['next_at']:
                gap['state']='RETRY_PROBE';continue
            del planned[sid];deferred_gaps+=1
        urgent=sorted((sid for sid in planned if planned[sid]['priority']=='urgent'),
                      key=lambda sid:updated.get(sid,0),reverse=True)
        periodic=sorted((sid for sid in planned if planned[sid]['priority']=='periodic'),
                        key=lambda sid:planned[sid]['last_replay_at'])
        cap=getattr(self,'cap',None) or {}
        # A remote owner's scope observation is a full owner snapshot per session (0.3 s median, up to 8 s over the
        # link, measured 2026-10-18). Observing all of them every cycle made one cycle take 120 s against the
        # configured 0.2 s owner poll, so an active session was never captured at its current revision and 82% of
        # recalls were LAGGING. For a remote owner: changed sessions first, then unchanged sessions re-observe their
        # scope in turn (oldest observation first) within a bounded slice of each cycle, the admitted changed sessions
        # are re-probed between those items, and full periodic replays are rate limited. Recall stays fenced by the
        # bridge's own fresh scope and revision on every request; capture still withdraws or replays on a scope
        # change when the session's turn comes.
        rotation=bool(getattr(self.coordinator.reader,'remote',False))
        last_periodic=self.__dict__.get('_last_periodic_at')
        min_interval=float(cap.get('periodic_replay_min_interval_s',60 if rotation else 0))
        selected=(periodic[0] if periodic and (last_periodic is None or time.monotonic()-last_periodic>=min_interval)
                  else None)
        # A batch of archived sessions becoming due together must not hold the
        # next active turn behind all their full histories. Rotate one oldest
        # periodic replay after changed/new sessions and cheap unchanged checks.
        # A change discovered in sync() still replays even when periodic work
        # was deferred. No deferral writes a refreshed admission or deadline.
        fast=[sid for sid in planned if sid not in urgent and sid!=selected]
        if rotation:fast.sort(key=lambda sid:planned[sid].get('scope_seen_at') or 0.0)
        # Responsive capture (2026-10-19): owner-to-capture latency was p50 1.24 s against the automatic recall's
        # 0.65 s admission wait, because a session changing during background work waited for the next cycle. The
        # sessions a recall is waiting for (wake datagrams) and those the listing shows active within hot_window_s
        # join this cycle's hot set, which is re-probed in one batched owner request between background items.
        woken,active=[],[]
        if rotation:
            wake=self._wake_listener()
            woken=self._woken_sessions(sessions)
            window_ms=float(cap.get('hot_window_s',300))*1000;now_ms=time.time()*1000
            active=[sid for sid in planned if updated.get(sid,0)>=now_ms-window_ms]
        result['scheduled']={'urgent':len(urgent),'periodic_due':len(periodic),**({'scope_gap_deferred':deferred_gaps} if deferred_gaps else {}),
                             **({'owner_transient_deferred':deferred_transient} if deferred_transient else {}),
                             'periodic_selected':int(selected is not None),
                             'periodic_deferred':max(0,len(periodic)-int(selected is not None))}
        slowest=[slowest]

        lane='urgent'

        def sync_one(sid,allow_periodic=False):
            directory=sessions[sid]
            if self.stopping():
                # Stopping (SIGTERM): the rest of the cycle is left for the next process; nothing is written for it.
                self.stats['skipped_for_stop']=self.stats.get('skipped_for_stop',0)+1
                return None
            try:
                transport=getattr(self.coordinator.reader,'transport_stats',None) or {}
                sent=(transport.get('requests',0),transport.get('bytes',0))
                began=time.monotonic();value=self.coordinator.sync(sid,directory,allow_periodic=allow_periodic)
                elapsed=time.monotonic()-began
                slowest[0]=max(slowest[0],elapsed)
                if elapsed>=.5:
                    observation={'event':'capture_slow_sync','session':digest(sid)[:16],
                                 'stage':lane,'ms':round(elapsed*1000,1),
                                 'path':value.get('path'),'state':value.get('state'),**self.coordinator.sync_phases,
                                 'owner_requests':transport.get('requests',0)-sent[0],'owner_bytes':transport.get('bytes',0)-sent[1]}
                    self.stats['last_slow_sync']=observation
                    log.info(json.dumps(observation))
                if value.get('path') in paths:paths[value['path']]+=1
                # A remote owner cannot attest scope for a session without this
                # epoch's journal, so its pre-T0 sessions surface as a scope GAP
                # instead of legacy quarantine. Either way they can never be
                # admitted in this epoch; settle them rather than re-reading
                # their whole history over the SSH link every cycle.
                legacy=(value.get('path')=='legacy_quarantined'
                        or (value.get('reason')=='owner_scope_unavailable' and getattr(self.coordinator.reader,'remote',False)))
                if legacy and isinstance(created.get(sid),int) and created[sid]<t0:
                    self._legacy_settled.add(sid)
                elif value.get('reason') in BACKOFF_GAP_REASONS:
                    gap=gaps.get(sid) or {'failures':0}
                    gap['failures']+=1
                    gap.update(state='DEFERRED_SCOPE_GAP',updated=updated.get(sid,0),
                               next_at=time.time()+min(max_s,initial_s*2**(gap['failures']-1)))
                    gaps[sid]=gap
                elif sid in gaps:
                    del gaps[sid]
                    paths['scope_gap_recovered']=paths.get('scope_gap_recovered',0)+1
                if value.get('lag_ms') is not None:
                    self.stats['capture_lag_ms']=(self.stats.get('capture_lag_ms',[])+[value['lag_ms']])[-200:]
                held_transient.pop(sid,None)
                state=value['state'];result['sessions'][state]=result['sessions'].get(state,0)+1
                self.stats['records_inserted']+=value.get('inserted',0)
                self.stats['sessions_synced']+=1
                self.stats['capture_scope_probe_reused']=getattr(self.coordinator, '_scope_probe_reused', 0)
                self.stats['capture_scope_probe_denied']=getattr(self.coordinator, '_scope_probe_denied', 0)
            except OwnerUnreachable as exc:
                # The owner did not finish this read (a timeout, an owner restart, a session that moved or is
                # mid-change): nothing was learned about the session's scope or history. Its prior admission stays,
                # nothing is withdrawn, and it is read again next cycle (2026-10-21: a large session's 27 s read
                # timeout became GAP owner_scope_unavailable + withdrawal whenever the identity probe answered).
                self.stats['errors']+=1
                self.stats['owner_transient']=self.stats.get('owner_transient',0)+1
                result['errors'].append({'source':'owner','session':sid,'error':type(exc).__name__,'reason':str(exc)[:80]})
                log.info(json.dumps({'event':'capture_owner_transient','session':digest(sid)[:16],
                                     'class':transient_class(str(exc)),'reason':str(exc)[:120]}))
                if not isinstance(exc,OwnerRevisionPending) and str(exc)!='remote_owner_cancelled':
                    held=held_transient.get(sid)
                    if held is None or held['reason']!=str(exc)[:120] or held['updated']!=updated.get(sid,0):
                        held={'reason':str(exc)[:120],'updated':updated.get(sid,0),'repeats':0,'next_at':None}
                    held['repeats']+=1
                    if held['repeats']>=t_after:
                        held['next_at']=time.time()+min(t_max,t_initial*2**min(20,held['repeats']-t_after))
                    held_transient[sid]=held
                # An unfinished read is not a negative scope decision. Mark
                # this attempt explicitly: a stale backoff entry cannot turn a
                # later ordinary exception into a retryable owner read.
                value=None if str(exc)=='remote_owner_cancelled' else {'state':'OWNER_TRANSIENT'}
            except Exception as exc:
                self.stats['errors']+=1
                result['errors'].append({'source':'owner','session':sid,'error':type(exc).__name__})
                value=None
                try:
                    if getattr(self.coordinator.reader,'remote',False):
                        self.coordinator._scope_unavailable(sid)
                    else:self.coordinator._denied(sid,self.coordinator._scope(directory,sid),None,
                                                  'UNAVAILABLE','owner_capture_unavailable')
                except Exception:pass
            if self.progress:self.progress()
            return value

        self.coordinator.__dict__['_cycle_probes']=None  # scheduling only: every sync reads its own probe
        planned_at=time.monotonic();eligible=set(woken+active)
        # Urgent work gets its first attempt in normal order. Recent/woken
        # urgency survives a transient failure without waiting for all history.
        hot=list(dict.fromkeys(sid for sid in woken+active if sid not in urgent));resynced=0
        for sid in urgent:
            value=sync_one(sid)
            if (value and (value.get('state')=='CURRENT' or
                    value.get('state')=='OWNER_TRANSIENT' and sid in eligible) and sid not in hot):hot.append(sid)
            if rotation:
                self._notice_changes(hot,sessions,updated,created)
                resynced+=self._sync_hot(hot,sessions,sync_one)
        hot.extend(sid for sid in woken+active if sid not in urgent and sid not in hot)
        if rotation:resynced+=self._sync_hot(hot,sessions,sync_one)
        urgent_done=time.monotonic()
        budget=float(cap.get('unchanged_scope_budget_s',1.0))
        rotated=deferred_rotation=0;spent=0.0
        lane='scope_rotation'
        for sid in fast:
            if rotation and rotated and spent>=budget:
                deferred_rotation+=1;continue
            began=time.monotonic();sync_one(sid);spent+=time.monotonic()-began;rotated+=1
            if rotation:resynced+=self._sync_hot(hot,sessions,sync_one)
        background_done=time.monotonic()
        if selected:
            lane='periodic'
            if rotation:resynced+=self._sync_hot(hot,sessions,sync_one)
            sync_one(selected,allow_periodic=True)
            self._last_periodic_at=time.monotonic()
        slowest=slowest[0]
        if rotation:
            seen=self.coordinator.__dict__.get('_scope_seen') or {}
            ages=[time.monotonic()-seen[sid] for sid in fast if sid in seen]
            self.stats['scope_rotation']={'checked':rotated,'deferred':deferred_rotation,'hot_resynced':resynced,
                                          'budget_s':budget,'oldest_scope_age_s':round(max(ages),1) if ages else None}
            self.stats['hot']={'sessions':len(hot),'woken_at_planning':len(woken),'active':len(active),
                               'woken_total':self.__dict__.get('_woken_total',0)}
        self.stats['last_stages_ms']={'listing':round((listed-start)*1000,1),'planning':round((planned_at-listed)*1000,1),
                                      'urgent':round((urgent_done-planned_at)*1000,1),
                                      'background':round((background_done-urgent_done)*1000,1),
                                      'periodic':round((time.monotonic()-background_done)*1000,1)}
        if self.skill_ledger:
            try:
                result['sop_deletion']=self.skill_ledger.invalidate_deleted_sources(
                    limit=128,after=self._skill_invalidation_cursor)
                self._skill_invalidation_cursor=result['sop_deletion']['next_cursor']
            except Exception as exc:
                result['errors'].append({'source':'sop_deletion','error':type(exc).__name__})
        every=(getattr(self,'cap',None) or {}).get('reconcile_seconds',C.DEFAULTS['capture']['reconcile_seconds'])
        if time.time()-getattr(self,'_last_reconcile',0.0)>every:
            # The owner-coordinated cycle never ran cycle()'s reconcile step; gap rows stayed open for sessions capture
            # could not act on any more (2026-10-24: 378 open rows, see reconcile_gaps).
            try:
                owner_listed=({i['id']:(i.get('location') or {}).get('directory') for i in infos} if listing_ok else None)
                result['gaps_resolved']=self.reconcile_gaps(owner_listed,created,t0)
            except Exception as exc:
                result['errors'].append({'source':'reconcile_gaps','error':type(exc).__name__})
            self._last_reconcile=time.time()
        self.stats['scope_gaps']={state:sum(1 for g in gaps.values() if g['state']==state)
                                  for state in ('DEFERRED_SCOPE_GAP','RETRY_PROBE')}
        self.stats['owner_transient_backoff']=sum(1 for h in held_transient.values() if h.get('next_at') is not None)
        self.stats.update(cycles=self.stats['cycles']+1,last_cycle_ms=round((time.monotonic()-start)*1000,1),
            last_listing_ms=round((listed-start)*1000,1),last_slowest_sync_ms=round(slowest*1000,1),
            last_cycle_at=now_iso(),last_result=result,last_scheduled=result['scheduled'],legacy_settled=settled,trusted_epoch=self.coordinator.epoch['epoch_id'],
            admission_states={row[0]:row[1] for row in self.store.q('SELECT state,count(*) FROM admission GROUP BY state')},
            owner_watermarks=[{'session':row[0],'owner_revision':row[1],'updated_at':row[2]}
                for row in self.store.q('SELECT session_id,owner_revision,updated_at FROM admission ORDER BY updated_at DESC LIMIT 100')])
        return result

    def _woken_sessions(self, sessions):
        """Discover sessions created since listing from a fresh owner point read.

        A wake requests scheduling only. Exact sync still verifies the current
        journal, scope, epoch, privacy and deletion before admitting any record.
        """
        wake = self.__dict__.get('_wake')
        result = []
        for sid in (wake.drain() if wake else []):
            if sid in self._legacy_settled:continue  # a recall in a pre-T0 session: it can never be admitted in this epoch
            if sid not in sessions:
                try:
                    reader = self.coordinator.reader
                    point = getattr(reader, 'session_directory', None)
                    directory = point(sid) if callable(point) else (self.api.session(sid).get('location') or {}).get('directory')
                    if not isinstance(directory, str) or (directory not in self.directories and
                            self.cap.get('native_owner_dynamic_scopes') is not True):
                        continue
                    sessions[sid] = directory
                except Exception:
                    continue
            result.append(sid)
        return result

    def _notice_changes(self,hot,sessions,updated,created):
        """List again during a long pass. A session that starts or moves after planning would otherwise wait for all of it."""
        now=time.monotonic();every=float((getattr(self,'cap',None) or {}).get('pass_relist_seconds',5))
        if now-self.__dict__.get('_relisted_at',now-every)<every:return
        self._relisted_at=now
        try:infos=self.sessions()
        except Exception:return
        # The gates planning applies, applied here too. When the cycle's own listing failed (an owner restart, a busy
        # owner), `sessions` held stored sessions only and this listing called every other session new: each was read
        # from the owner and its gap recorded and logged again (2026-11-12: the same 1,529 sessions, twelve times in
        # three days; 1,527 of them created before T0).
        remote=bool(getattr(self.coordinator.reader,'remote',False));t0=self.coordinator.epoch['t0_unix_ms']
        gaps=self.__dict__.get('_scope_gaps') or {};now_wall=time.time()
        for info in infos:
            sid=info['id'];at=millis((info.get('time') or {}).get('updated')) or 0
            if sid in sessions and at==updated.get(sid,0):continue
            directory=(info.get('location') or {}).get('directory')
            if directory is None or (directory not in self.directories and self.cap.get('native_owner_dynamic_scopes') is not True):continue
            if sid in self._legacy_settled:continue
            made=millis((info.get('time') or {}).get('created'))
            if remote and isinstance(made,int) and made<t0:
                self._legacy_settled.add(sid);continue
            gap=gaps.get(sid)
            if gap is not None and at==gap['updated'] and now_wall<gap['next_at']:continue  # still waiting out its backoff
            sessions[sid]=directory;updated[sid]=at
            created.setdefault(sid,made)
            if sid not in hot:hot.append(sid)

    def _sync_hot(self,hot,sessions,sync_one):
        """Re-probe the hot sessions in one batched owner request; one that changed is synced now.

        Hot: this cycle's admitted changed sessions, sessions the listing shows active, and sessions a recall is
        waiting for (drained from the wake socket here, between background items). Keeps an active turn's capture
        within one background item instead of one whole cycle. A synced session that is not CURRENT leaves the hot
        list, so a denial cannot loop. Explicit transient reads retain their
        scheduling place while honoring the existing owner retry backoff."""
        wake=self.__dict__.get('_wake')
        woken=[sid for sid in self._woken_sessions(sessions) if sid not in hot]
        if woken:
            self._woken_total=self.__dict__.get('_woken_total',0)+len(woken)
            hot.extend(woken)
        if not hot:return 0
        now=time.time();held=self.__dict__.get('_owner_transient',{})
        ready=[sid for sid in hot if not held.get(sid,{}).get('next_at') or held[sid]['next_at']<=now]
        if not ready:return 0
        prefetch=getattr(self.coordinator,'prefetch_probes',None)
        changed=[]
        try:
            if prefetch:prefetch(ready)  # scheduling only; deferred sessions do no owner IO
            for sid in ready:
                try:urgent=self.coordinator.capture_schedule(sid,sessions[sid])['priority']=='urgent'
                except Exception:urgent=False
                if urgent:changed.append(sid)
        finally:
            self.coordinator.__dict__['_cycle_probes']=None  # every sync reads its own probe
        resynced=0
        for sid in changed:
            value=sync_one(sid);resynced+=1
            if (not value or value.get('state') not in ('CURRENT','OWNER_TRANSIENT')) and sid in hot:hot.remove(sid)
        return resynced

    def _wake_listener(self):
        """Capture's end of the recall wake socket; None when it cannot be bound (capture works as before)."""
        if '_wake' not in self.__dict__:
            self._wake=None
            cap,cfg=getattr(self,'cap',None) or {},getattr(self,'cfg',None)
            if cfg and cap.get('recall_wake',True) is not False:
                try:
                    from .wake import WakeListener
                    self._wake=WakeListener(C.state_path(cfg,'capture-wake.sock'))
                except (OSError,KeyError):
                    self._wake=None
        return self._wake

    def _quiet_close(self):
        cutoff = (time.time() - QUIET_CLOSE_SECONDS) * 1000
        for row in self.store.q("SELECT session_id, directory, info_json FROM sessions WHERE deleted_at IS NULL AND time_updated<? "
                                "AND time_updated>?", (cutoff, cutoff - 86400_000)):
            info = json.loads(row[2])
            # Only the trailing open turn can change here: start after the latest idle marker.
            self.compose_session(row[0], self.scope_for(row[1]), info, since=now_iso())


def _sk(scope):
    from .store import scope_key
    return scope_key(scope)


def _prune(known):
    if len(known) <= KNOWN_WINDOW:
        return known
    keep = sorted(known.items(), key=lambda kv: kv[1][1] or 0)[-KNOWN_WINDOW:]
    return dict(keep)


def _min_time(current, recs):
    times = [r.get("event_time") for r in recs if r.get("event_time")]
    if not times:
        return current
    m = min(times)
    return m if current is None or m < current else current
