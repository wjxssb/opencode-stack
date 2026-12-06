"""Outbox -> Hindsight delivery worker.

A delivery is ACKed only after the async operation completed AND the stored
document reads back with the exact text and payload hash. Operation IDs are
UUID5(engine commit, bank, document, payload hash): a new revision never reuses
an operation ID (the engine's replay check only compares bank/type).

Quarantined items (lease expired after dispatch) are reconciled automatically,
but only by authoritative readback of the operation and document -- never by
the passage of time.
"""
from __future__ import annotations

from hashlib import sha256
import http.client
import json
import logging
import re
import socket
import threading
import time
from urllib.parse import quote, urlsplit
import uuid

from .store import digest, jdump

log = logging.getLogger("engmem.deliver")
LANE_PRIORITY = {"episodes": 0, "claims": 1}
# What Hindsight removes from text at its retain ingress (hindsight_api.engine.llm_wrapper.sanitize_text: ASCII control
# characters except tab, newline and carriage return, and lone surrogates). The stored original_text of a document is
# our text after this, so readback compares against the same.
HINDSIGHT_UNSAFE_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")


class BackendError(RuntimeError):
    def __init__(self, status, reason="backend_error"):
        self.status = status
        super().__init__(f"{reason}:{status}" if status else reason)


class OwnerAdmissionDeferred(BackendError):
    """No dispatch: a fresh owner snapshot is unavailable or capture is behind."""
    def __init__(self, state):
        self.state = state
        super().__init__(None, 'delivery_owner_waiting:' + state)


class Hindsight:
    def __init__(self, base_url, token, timeout=10):
        u = urlsplit(base_url)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "::1") or not u.port or u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
            raise ValueError("loopback Hindsight origin required")
        self.host, self.port, self.token, self.timeout = u.hostname, u.port, token, timeout

    def request(self, method, path, body=None, timeout=None, allow=(200, 201, 202), *, job_id=None, timings=None):
        """``timings``, when given, receives the client-side stages in ms (connect, send, server wait to the response
        head, body read, decode) and the request/response bytes: what a slow recall spent where (2026-10-21)."""
        timeout = timeout or self.timeout
        started = time.monotonic()
        def mark(name, since):
            if timings is not None:
                now = time.monotonic()
                timings[name] = round((now - since) * 1000, 1)
                return now
            return since
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        response = [None]
        expired = threading.Event()
        def interrupt():
            expired.set()
            _shutdown(conn)
            try:
                response[0].fp.raw._sock.shutdown(socket.SHUT_RDWR)
            except (AttributeError, OSError):
                pass
        timer = threading.Timer(timeout, interrupt)
        timer.daemon = True
        timer.start()
        try:
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.token}
            if job_id is not None:headers['X-Engmem-Job-ID']=job_id
            payload = None if body is None else json.dumps(body, ensure_ascii=False).encode()
            if timings is not None:
                timings['request_bytes'] = len(payload or b'')
                conn.connect()
                at = mark('connect_ms', started)
            else:
                at = started
            conn.request(method, path, payload, headers)
            at = mark('send_ms', at)
            resp = conn.getresponse()
            at = mark('server_ms', at)
            response[0] = resp
            if expired.is_set():
                raise TimeoutError("hindsight_deadline")
            raw = resp.read(8_000_001)
            at = mark('read_ms', at)
            if expired.is_set():
                raise TimeoutError("hindsight_deadline")
            if len(raw) > 8_000_000:
                raise BackendError(resp.status, "response_too_large")
            if resp.status not in allow:
                raise BackendError(resp.status)
            value = json.loads(raw) if raw else {}
            if timings is not None:
                timings['response_bytes'] = len(raw)
                mark('decode_ms', at)
            return resp.status, value
        except (OSError, http.client.HTTPException) as exc:
            # Our whole-request timer closes the socket, so a deadline can
            # surface as EOF/reset before getresponse/read returns normally.
            if expired.is_set() or isinstance(exc, TimeoutError):
                raise TimeoutError("hindsight_deadline") from None
            if isinstance(exc, http.client.HTTPException):
                # Keep an unrelated peer disconnect distinct from our timeout.
                # No retry: a mutating request may already have been accepted.
                raise BackendError(None, "transport_error") from None
            raise
        finally:
            timer.cancel()
            if response[0] is not None:
                response[0].close()
            conn.close()

    def health(self):
        try:
            status, payload = self.request("GET", "/health", timeout=1.0, allow=(200, 503))
            return status == 200, payload
        except (OSError, ValueError, BackendError):
            return False, {}


def _shutdown(conn):
    try:
        if conn.sock:
            conn.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def bank_id(instance, scope, lane, privacy_epoch=2, *, trust_epoch_id=None):
    from .scope import FIELDS
    if privacy_epoch != 2:
        raise ValueError('fresh_privacy_v2_namespace_required')
    scope = scope.as_dict() if hasattr(scope, "as_dict") else scope
    if not instance or any(field not in scope for field in FIELDS):
        raise ValueError('full_scope_required')
    key = [instance, privacy_epoch, [scope[field] for field in FIELDS], lane]
    if trust_epoch_id:key.append(trust_epoch_id)
    return "engmem-p2-" + sha256(jdump(key).encode()).hexdigest()[:40]


# A hosted model attributed the header's "Turn outcome" to the user; keep the
# authority lanes explicit (policy text, not evidence to extract).
EPISODE_CONTEXT = (
    "Engineering memory episode digest: deterministic lines of canonical evidence, each labelled "
    "[short-id AUTHORITY state]. This context is policy, not evidence; extract no facts from it. "
    "Keep authority lanes separate in every fact. The header (project, session, time, Turn outcome) is "
    "episode metadata about the turn lifecycle only: never attribute it to the user or to a tool. "
    "USER_DECLARED facts come only from USER_DECLARED lines; tool facts only from TOOL_REPORTED or "
    "OWNER_REPORTED lines with their own state and exit code, even when the turn outcome differs; "
    "assistant narration is CLAIM_ONLY. Preserve exact identifiers, short ids and times; never merge "
    "lanes or invent outcomes.")
CLAIM_CONTEXT = "Engineering memory assistant narration: CLAIM_ONLY, never evidence of execution or success"


def bank_path(bank, suffix=""):
    return "/v1/default/banks/" + quote(bank, safe="") + suffix


def operation_id(h, bank, d, attempt):
    """The Hindsight operation id of one delivery attempt (attempt 1 keeps the original, unsuffixed id)."""
    op_key = [h["engine_commit"], bank, d["document_id"], d["payload_hash"]]
    if attempt > 1:
        op_key.append(attempt)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, jdump(op_key)))


class Deliverer:
    def __init__(self, cfg, store, hindsight: Hindsight, gate_status=None):
        self.cfg, self.store, self.hs = cfg, store, hindsight
        self.h = cfg["hindsight"]
        if self.h.get('privacy_epoch') != 2 or self.h['service_instance_id'] in ('engmem-prod-1', 'engmem-qual'):
            raise ValueError('fresh_privacy_v2_configuration_required')
        self.d = cfg["delivery"]
        self.gate_status = gate_status
        # Set by the service loop: a stop request ends a wait for a dispatched retain instead of outliving systemd's
        # stop timeout (2026-10-21: a stop during a 240 s readback wait was killed after 90 s).
        self.stop = None
        self._release_checked = {}
        self._reconcile_cursor = None
        self._crash_requeue_at = None
        self.worker = f"deliver-{uuid.uuid4().hex[:8]}"
        self.epoch=store.trusted_epoch()
        self.jobs=None
        if 'remote_owner' in cfg['opencode']:
            from .coordinator import configured_epoch
            expected=configured_epoch(cfg)
            if not expected:raise ValueError('remote_owner_qualified_epoch_required')
            store.bind_privacy_namespace(self.h['service_instance_id'],self.h['privacy_epoch'],verify_only=True)
            if self.epoch != expected:
                raise ValueError('remote_owner_bound_epoch_mismatch')
            if expected['hindsight_namespace'] != self.h['service_instance_id']:
                raise ValueError('remote_owner_epoch_namespace_mismatch')
        if not self.epoch and cfg.get('trusted_memory_epoch'):
            # Capture binds T0 into the store on its first cycle. Starting earlier
            # would deliver without durable jobs, which the job-gated API rejects
            # and quarantines; exit so the service manager retries after capture.
            raise RuntimeError('trusted_epoch_not_yet_bound_by_capture')
        if self.epoch:
            from .job_budget import JobLedger
            from .coordinator import configured_owner_reader
            gate=cfg['llm_gate']
            if gate.get('require_jobs') is not True:raise ValueError('durable_jobs_required_for_epoch')
            self.jobs=JobLedger(gate['job_ledger_path'],allowed_root=gate['job_ledger_root'])
            self.owner=configured_owner_reader(cfg)
            # Verified folds survive a deliver restart (fold_checkpoint), as for capture and the bridge: a cold fold of a
            # long session costs ~35 s and ~660 MB here (2026-10-21: deliver was OOM-killed six times on one).
            from .fold_checkpoint import attach as attach_checkpoints
            attach_checkpoints(self.owner, cfg, 'deliver')
            # Fencing needs a verdict and a watermark, no parsed row: 2 GB peak here (2026-11-05).
            if getattr(self.owner, 'remote', False):
                self.owner.lean_rows = True
        self.stats = {"acked": 0, "failed": 0, "quarantined": 0, "reconciled": 0, "deferred_busy": 0,
                      "last_error": None, "last_ok_at": None, "retain_seconds": []}

    @staticmethod
    def _job_id(bank, delivery_id, attempt):
        key=[bank,delivery_id]
        if attempt>1:key.append(attempt)
        return 'retain:'+digest(key)

    def _prior_job_barrier(self, bank, delivery):
        """An attempt suffix cannot turn an unknown result into a new request.

        Historical jobs have no delivery field, so inspect their deterministic
        IDs across the whole configured retry range, including when a pending
        row has been returned to attempt one. Known failure with no unknown or
        unsettled call remains eligible for the existing bounded retry policy.
        This reads durable outcomes and never resets, refunds or replays them.
        """
        if self.jobs is None:return None
        maximum=max(self.store.max_attempts,delivery.get('attempts',0),1)
        released=self._released_attempts(delivery['delivery_id'])
        for attempt in range(1,maximum+1):
            if attempt in released:continue  # an unknown outcome proven over with nothing stored (_release_unknown)
            try:job=self.jobs.get(self._job_id(bank,delivery['delivery_id'],attempt))
            except ValueError as error:
                if str(error)=='unknown_job':continue
                raise
            calls=job.get('call_records')
            if not isinstance(calls,list):return 'delivery_prior_job_outcome_unverified'
            if job['status']=='AMBIGUOUS' or any(call.get('status')!='SETTLED' for call in calls):
                return 'delivery_prior_job_outcome_unknown'
            if job['status']=='COMPLETED':return 'delivery_prior_job_completed_requires_readback'
            if job['status'] not in ('FAILED','CANCELLED','BUDGET_EXHAUSTED'):
                return 'delivery_prior_job_not_settled'
        return None

    RELEASE_REASON = 'unknown_outcome_released'
    # A quarantined retain's release is reconsidered at most this often (each check reads every unknown attempt's
    # operation from Hindsight); its plain readback still runs on every pass, as before.
    RELEASE_RECHECK_SECONDS = 60.0

    def _released_attempts(self, delivery_id):
        out = set()
        for row in self.store.q("SELECT detail_json FROM reconciliations WHERE delivery_id=?", (delivery_id,)):
            try:
                detail = json.loads(row[0])
            except (TypeError, ValueError):
                continue
            if detail.get('reason') == self.RELEASE_REASON:
                out.update(a for a in (detail.get('receipt') or {}).get('released_unknown_attempts') or [] if isinstance(a, int))
        return out

    def _release_unknown(self, bank, d, status):
        """Attempts whose unknown outcome may be retried now, else None.

        An unknown outcome (the caller timed out, the provider's answer could not be verified) blocks a retry because
        a call might still be generating and a second one would race it. Once every such attempt's job is terminal, the
        gate's longest call window has passed since (no call of it can still be in flight), Hindsight reports each of
        their operations failed (nothing was stored) and the backend has since answered a call, the user switched the
        memory model, or another backend can serve the retry (deliver_one then passes the failed one over), the retain
        is offered again as a new attempt, charged like any other. 2026-10-21: switching away
        from a backend that timed out left 28 retains quarantined for manual reconciliation."""
        if self.jobs is None or not isinstance(status, dict):
            return None
        window = status.get('call_window_seconds')
        if not isinstance(window, (int, float)) or status.get('selection_rejected'):
            return None
        try:
            self._item(d)  # still the current revision of an admitted episode: a stale one is never offered again
        except Exception:
            return None
        released, unknown = self._released_attempts(d['delivery_id']), []
        for attempt in range(1, max(self.store.max_attempts, d.get('attempts', 0), 1) + 1):
            if attempt in released:
                continue
            try:
                job = self.jobs.get(self._job_id(bank, d['delivery_id'], attempt))
            except ValueError as error:
                if str(error) == 'unknown_job':
                    continue
                return None
            calls = job.get('call_records') or []
            if job['status'] in ('FAILED', 'CANCELLED', 'BUDGET_EXHAUSTED') and all(c.get('status') == 'SETTLED' for c in calls):
                continue
            if job['status'] not in ('AMBIGUOUS', 'FAILED', 'CANCELLED', 'BUDGET_EXHAUSTED'):
                return None
            if time.time() - float(job['updated']) < window:
                return None
            _, opr = self.hs.request("GET", bank_path(bank, "/operations/" + self._operation_id(bank, d, attempt)), allow=(200, 404))
            if not opr or opr.get('status') not in ('failed', 'cancelled'):
                return None
            unknown.append((attempt, job))
        if not unknown:
            return None
        last = max(float(job['updated']) for _, job in unknown)
        refs = {((job.get('spec') or {}).get('remote_selection') or {}).get('model_ref') for _, job in unknown}
        active = (status.get('selection') or {}).get('active')
        answered = isinstance(status.get('last_completed_at'), (int, float)) and status['last_completed_at'] > last
        switched = isinstance(active, str) and None not in refs and active not in refs
        # Another backend that can serve now takes the retry (deliver_one passes the failed one over): the retry does
        # not go back into the backend whose outcome is unknown.
        failover = None not in refs and any(c.get('ref') not in refs for c in self._usable(status))
        if status.get('backend_rejecting') and not failover:
            return None
        return [attempt for attempt, _ in unknown] if answered or switched or failover else None

    # An attempt that failed before any model call was reserved says nothing about the document: the lane refused, or the gate was busy
    # with a long read. That is a wait, not an attempt (2026-11-06: refused reservations and reserve timeouts took documents to quarantine).
    # It counts for the wait only, up to this, so a gate that keeps refusing is asked less often and never pushed.
    REFUSED_WAIT_S = 300.0
    # A day of such waits. Past it, something about the document is the likelier cause, and the attempts count, so it ends where it can be seen.
    REFUSED_FREE_MAX = 288

    def _free_attempts(self, bank, delivery):
        """Attempts that the backend refused outright before generating anything (quota, rate limit, credentials):
        they do not count toward the delivery's retry limit, so an outage of the memory model cannot deadletter retains.
        The gate holds every retain back while the backend keeps refusing, so these attempts stay few. Attempts whose
        job failed before reserving any call (nothing reached a model) are free too, up to REFUSED_FREE_MAX."""
        if self.jobs is None or not hasattr(self.jobs, 'rejected_without_generation'):
            return 0
        free = unreserved = 0
        for attempt in range(1, delivery.get('attempts', 0) + 1):
            job = self._job_id(bank, delivery['delivery_id'], attempt)
            try:
                if self.jobs.rejected_without_generation(job):
                    free += 1
                elif (unreserved < self.REFUSED_FREE_MAX and hasattr(self.jobs, 'failed_before_any_call')
                        and self.jobs.failed_before_any_call(job)):
                    free += 1
                    unreserved += 1
            except Exception:
                pass
        return free

    def _item(self, d, *, check_admission=True):
        body = d["body"]
        scope = body["metadata"]["scope"]
        if self.epoch and check_admission:
            from .coordinator import owner_admission
            ep=self.store.episode(body['metadata']['episode_id'])
            if (not ep or ep['status']=='deleted' or ep['revision']!=body['metadata']['revision']
                    or ep['trust_epoch_id']!=self.epoch['epoch_id']
                    or body['metadata'].get('trust_epoch_id')!=self.epoch['epoch_id']):
                raise BackendError(None,'delivery_epoch_or_episode_not_current')
            decision = owner_admission(self.owner,self.store,ep['session_id'],scope,self.epoch)
            if not decision['allowed']:
                if decision.get('state') in ('LAGGING', 'UNAVAILABLE'):
                    raise OwnerAdmissionDeferred(decision['state'])
                raise BackendError(None,'delivery_owner_not_current')
            for eid in body.get('member_ids') or []:
                record=self.store.get(eid)
                if not record or not self.store.record_trusted(record) or self.store.tombstoned([eid]):
                    raise BackendError(None,'delivery_source_not_admitted')
        lane = d["lane"]
        bank = bank_id(self.h["service_instance_id"], scope, lane, self.h['privacy_epoch'],
                       trust_epoch_id=self.epoch['epoch_id'] if self.epoch else None)
        meta = {k: (v if isinstance(v, str) else jdump(v)) for k, v in body["metadata"].items() if v is not None}
        meta.update(payload_hash=d["payload_hash"], engine_commit=self.h["engine_commit"], lane=lane,
                    member_ids=jdump(body.get("member_ids") or [])[:60000])
        item = {"content": body["text"], "timestamp": body.get("timestamp") or "unset",
                "context": ("Engineering memory " + ("episode digest: deterministic lines of canonical evidence with authority labels"
                                                     if lane == "episodes" else
                                                     "assistant narration: CLAIM_ONLY, never evidence of execution or success")),
                "metadata": meta, "document_id": d["document_id"], "update_mode": "replace",
                "tags": [f"lane:{lane}", f"project:{scope['project_id']}"]}
        op = operation_id(self.h, bank, d, d.get('attempts', 0))
        return bank, op, {"items": [item], "async": True, "operation_id": op}

    def _operation_id(self, bank, d, attempt):
        return operation_id(self.h, bank, d, attempt)

    def readback(self, bank, op, d, expected_text):
        _, opr = self.hs.request("GET", bank_path(bank, "/operations/" + op), allow=(200, 404))
        status = opr.get("status") if opr else "not_found"
        if status != "completed":
            return {"status": status or "unknown"}
        _, doc = self.hs.request("GET", bank_path(bank, "/documents/" + quote(d["document_id"], safe="")))
        meta = doc.get("document_metadata") or {}
        # Hindsight stores the text without the control characters it strips at ingress (an episode quoting binary tool
        # output carries NUL bytes): such a document is this delivery's when it matches our text after the same strip.
        # Before 2026-10-22 the exact comparison quarantined completed retains as superseded_or_mismatch forever.
        stored = doc.get("original_text")
        same_text = stored == expected_text or (isinstance(stored, str) and isinstance(expected_text, str)
                                                and stored == HINDSIGHT_UNSAFE_TEXT.sub("", expected_text))
        if doc.get("id") != d["document_id"] or not same_text or meta.get("payload_hash") != d["payload_hash"]:
            # A newer revision may legitimately have replaced this one.
            return {"status": "superseded_or_mismatch", "stored_payload_hash": meta.get("payload_hash")}
        return {"status": "completed", "operation_id": op, "bank_id": bank, "document_id": d["document_id"],
                "payload_hash": d["payload_hash"], "memory_unit_count": doc.get("memory_unit_count")}

    # The longest a delivery waits inline for the gate's spacing to pass, instead of being deferred for 30 s.
    GATE_SPACING_WAIT_S = 10.0

    @staticmethod
    def _usable(status):
        """The gate's production backends (in order) that can serve now: servable, ready and not held off."""
        candidates = status.get("candidates") if isinstance(status, dict) else None
        return [c for c in candidates if c.get("servable") and c.get("ready", True) and not c.get("rejecting")] \
            if isinstance(candidates, list) else []

    def _backends_to_avoid(self, d):
        """The backend to pass over for this retain's retry when another can serve, judged by the attempts that reached
        a backend (attempts that failed before any call was reserved say nothing about one and are looked past; 2026-10-22:
        a reserve timeout on the Gemini fallback sent a retry back to the local model that had cut it):
        - the last one failed as a backend: refused outright (nothing generated), an unknown outcome (timed out,
          unverified), or an answer cut at its output cap (the same input would be cut again there);
        - or the last two failed on the same backend whatever the reason (2026-10-22: a dense 24 000-character episode was
          cut, then answered off-schema, by the local model). A single failed answer (malformed JSON) retries in place."""
        if self.jobs is None or d.get("action") != "retain" or d.get("attempts", 0) < 2:
            return set()
        reached = []
        try:
            bank = self._item(d)[0]
            for attempt in range(d["attempts"] - 1, 0, -1):
                job_id = self._job_id(bank, d["delivery_id"], attempt)
                if getattr(self.jobs, "failed_before_any_call", lambda _: False)(job_id):
                    continue
                try:
                    job = self.jobs.get(job_id)
                except (KeyError, ValueError):
                    continue  # this attempt never reached Hindsight
                ref = ((job.get("spec") or {}).get("remote_selection") or {}).get("model_ref")
                if not reached:
                    calls = job.get("call_records") or []
                    unknown = job["status"] == "AMBIGUOUS" or any(c.get("status") != "SETTLED" for c in calls)
                    refused = bool(getattr(self.jobs, "rejected_without_generation", lambda _: False)(job_id))
                    capped = bool(getattr(self.jobs, "hit_output_cap", lambda _: False)(job_id))
                    if ref and (unknown or refused or capped):
                        return {ref}
                reached.append((ref, job["status"]))
                if len(reached) == 2:
                    break
        except Exception:
            return set()
        if len(reached) == 2 and reached[0][0] and reached[0][0] == reached[1][0] and all(s == "FAILED" for _, s in reached):
            return {reached[0][0]}
        return set()

    def gate_quiet(self, avoid=None):
        """Whether the shared model gate admits a retain now.

        The gate owns the shared-model policy and reports the idle time it requires (``required_quiet``): on a local
        model shared with user traffic that is its long quiet window; on its own hosted lane only a short spacing
        between calls. Delivery used its own 45 s on top of that, a rule from the shared local model, so on the hosted
        lane every retain was followed by >= 45 s of forced idle (2026-10-21: idle gap between back-to-back retain calls
        p50 66 s, minimum 47 s, against calls of p50 87 s; queue wait p95 2 376 s). A gate that is idle and only short
        of its spacing is waited for inline (at most GATE_SPACING_WAIT_S); a call in flight or no budget still defers.
        A gate that does not report ``required_quiet`` keeps the configured delivery quiet time."""
        if self.gate_status is None:
            return True
        self.chosen_model = None
        avoid = getattr(self, 'avoid', ()) if avoid is None else avoid
        try:
            for waited in (False, True):
                s = self.gate_status()
                need = float(s["required_quiet"]) if isinstance(s.get("required_quiet"), (int, float)) else float(self.d["quiet_seconds"])
                quiet = float(s.get("quiet_seconds", 0))
                if s.get("budget_remaining", 0) <= 0:
                    return False
                candidates = s.get("candidates")
                if isinstance(candidates, list) and candidates:
                    # Production order (local first, then Gemini): the first backend that can serve now takes the
                    # retain. One that is merely busy (the user's own traffic on the local engine) is waited for, not
                    # skipped; one that cannot serve (not servable, held off after a refusal, its engine not ready)
                    # passes the retain to the next. None available: the retain waits, no attempt spent.
                    usable = self._usable(s)
                    if not usable:
                        self.stats["last_defer"] = "no_memory_backend_available:" + ",".join(
                            "%s=%s" % (c.get("ref"), c.get("reason") or ("held_%s" % (c.get("rejecting") or {}).get("status")
                                                                         if c.get("rejecting") else "not_ready"))
                            for c in candidates)[:300]
                        return False
                    # The backend whose refusal or unknown outcome ended this retain's previous attempt is passed
                    # over for its retry when another can serve (the hold it got may lapse just before the retry).
                    chosen = next((c for c in usable if c["ref"] not in avoid), usable[0])
                    self.chosen_model = chosen["ref"]
                    need = float(chosen.get("required_quiet", need))
                    quiet = float(chosen.get("quiet_seconds", 0))
                    if quiet >= need:
                        return True
                    if waited or not (quiet > 0 and need - quiet <= self.GATE_SPACING_WAIT_S):
                        self.stats["last_defer"] = "backend_busy:%s" % chosen["ref"]
                        return False
                    stop = getattr(self, 'stop', None)
                    if stop is not None:
                        if stop.wait(need - quiet):
                            return False
                    else:
                        time.sleep(need - quiet)
                    continue
                if s.get("selection_rejected"):
                    # The user's memory model pick cannot be served (not in the catalog, unreadable controls): wait for
                    # another pick instead of failing retains against it.
                    self.stats["last_defer"] = "memory_model_not_selectable:%s" % s["selection_rejected"]
                    return False
                if s.get("backend_rejecting"):
                    # The selected backend refused its last call (quota, rate limit, credentials): hold retains back
                    # until its retry time instead of sending each one into the same refusal.
                    self.stats["last_defer"] = "backend_rejecting:%s" % s["backend_rejecting"].get("status")
                    return False
                if quiet >= need:
                    return True
                # Idle and only short of the spacing: wait it out once, then judge the gate afresh.
                if waited or not (quiet > 0 and need - quiet <= self.GATE_SPACING_WAIT_S):
                    return False
                stop = getattr(self, 'stop', None)
                if stop is not None:
                    if stop.wait(need - quiet):
                        return False
                else:
                    time.sleep(need - quiet)
            return False
        except Exception:
            return False

    def deliver_one(self, d):
        did, token = d["delivery_id"], d["lease_token"]
        if d["action"] == "delete":
            bank = bank_id(self.h["service_instance_id"], d["body"].get("scope") or self._scope_of(d), d["lane"], self.h['privacy_epoch'],
                           trust_epoch_id=self.epoch['epoch_id'] if self.epoch else None)
            self.store.mark_dispatching(did, token)
            status, _ = self.hs.request("DELETE", bank_path(bank, "/documents/" + quote(d["document_id"], safe="")),
                                        allow=(200, 404))
            self.store.ack(did, token, {"status": "deleted" if status == 200 else "absent", "bank_id": bank})
            self.stats["acked"] += 1
            return "deleted"
        if d["lane"] not in self.h["deliver_lanes"]:
            self.store.ack(did, token, {"status": "lane_disabled"})
            return "skipped"
        self.avoid = self._backends_to_avoid(d)
        if not self.gate_quiet():
            self.store.fail(did, token, "shared_model_busy", defer_only=True)
            self.stats["deferred_busy"] += 1
            return "deferred"
        bank, op, body = self._item(d)
        job_id=None
        if self.jobs:
            from .job_budget import JobLimits, payload_hash, JobStopped
            attempt = d.get('attempts', 0)
            try:barrier=self._prior_job_barrier(bank,d)
            except Exception:barrier='delivery_prior_job_history_unverified'
            if barrier:
                self.stats['quarantined']+=1
                return self.store.fail(did,token,barrier,ambiguous=True)
            job_id=self._job_id(bank,did,attempt)
            policy=self.d.get('job_limits') or {'max_rounds':1,'max_calls':8,'max_prompt_tokens':65536,'max_completion_tokens':16000}
            limits=JobLimits(**policy,deadline=time.time()+self.d.get('job_deadline_seconds',1800))
            bound={}
            if getattr(self.owner,'remote',False):
                from .remote_selection import bind_delivery
                try:existing=self.jobs.get(job_id)['spec']
                except ValueError:existing=None
                if existing is not None and 'remote_selection' not in existing:
                    raise ValueError('remote_delivery_legacy_job_binding_refused')
                bound['remote_selection']=bind_delivery(self.cfg,self.store,self.owner,d,
                    existing_binding=existing['remote_selection'] if existing else None,
                    model_ref=getattr(self,'chosen_model',None))
            self.jobs.create(job_id,bank,'retain',limits,payload_hash(body),scope_hash=payload_hash(d['body']['metadata']['scope']),attempt=attempt,**bound)
            try:self.jobs.checkpoint(job_id)
            except JobStopped as exc:
                self.store.fail(did,token,'job_'+exc.status.lower(),ambiguous=True)
                return 'quarantined'
        started = time.monotonic()
        self.store.mark_dispatching(did, token)
        args={'job_id':job_id} if job_id else {}
        try:
            self.hs.request("POST", bank_path(bank, "/memories"), body, timeout=30,**args)
        except BackendError as exc:
            # The engine answered that it failed (2026-11-06: Postgres out of shared memory, a 500): a transient fault of the engine's,
            # and no attempt of this document's, when the engine has no operation for it. Anything else stays what it was: unknown.
            if not (isinstance(exc.status, int) and exc.status >= 500) or self.readback(bank, op, d, body["items"][0]["content"])["status"] != "not_found":
                raise
            if job_id:
                try:self.jobs.fail(job_id,'engine_refused_the_retain')
                except Exception:pass
            self.stats["engine_refused"] = self.stats.get("engine_refused", 0) + 1
            self.stats["last_error"] = str(exc)
            return self.store.fail(did, token, "engine_refused:" + str(exc.status), ambiguous=False, charged_attempts=d.get("attempts", 0) - self._free_attempts(bank, d),
                                   wait=self.REFUSED_WAIT_S)
        deadline = time.monotonic() + self.d["operation_wait_seconds"]
        last_renew = time.monotonic()
        while True:
            rb = self.readback(bank, op, d, body["items"][0]["content"])
            if rb["status"] == "completed":
                self.store.ack(did, token, rb)
                self.stats["acked"] += 1
                self.stats["last_ok_at"] = time.time()
                self.stats["retain_seconds"] = (self.stats["retain_seconds"] + [round(time.monotonic() - started, 1)])[-200:]
                return "acked"
            if rb["status"] in ("failed", "cancelled", "superseded_or_mismatch"):
                charged = d.get("attempts", 0) - self._free_attempts(bank, d)
                is_retryable = rb["status"] in ("failed", "cancelled") and charged < getattr(self.store, "max_attempts", 5)
                if is_retryable and self.jobs:
                    try:barrier=self._prior_job_barrier(bank,d)
                    except Exception:barrier='delivery_prior_job_history_unverified'
                    if barrier:
                        self.stats['quarantined']+=1
                        return self.store.fail(did,token,barrier,ambiguous=True)
                # A refused attempt is a wait: nothing about the document changed, and the next try should not come at once.
                refused = job_id is not None and hasattr(self.jobs, 'failed_before_any_call') and self.jobs.failed_before_any_call(job_id)
                st = self.store.fail(did, token, "retain_" + rb["status"], ambiguous=not is_retryable, charged_attempts=charged,
                                     wait=self.REFUSED_WAIT_S if refused else None)
                self.stats["failed"] += 1
                self.stats["last_error"] = "retain_" + rb["status"]
                return st
            if time.monotonic() >= deadline:
                st = self.store.fail(did, token, "operation_not_settled", ambiguous=True)
                self.stats["quarantined"] += 1
                return st
            if time.monotonic() - last_renew > 60:
                self.store.renew(did, token, self.d["lease_seconds"])
                last_renew = time.monotonic()
            if self.stop is not None and self.stop.wait(2.0):
                # Dispatched and not yet settled: quarantined now, so the next start settles it by readback
                # (reconcile_quarantined) instead of waiting out the lease.
                st = self.store.fail(did, token, "worker_stopped_awaiting_operation", ambiguous=True)
                self.stats["quarantined"] += 1
                return st
            if self.stop is None:
                time.sleep(2.0)

    def _scope_of(self, d):
        ep = self.store.episode(d["document_id"].split(":")[0])
        if not ep:
            raise BackendError(None, "delete_scope_unknown")
        rec = self.store.get(ep["closing_ref"])
        from .scope import FIELDS
        return {k: rec[k] for k in FIELDS}

    def reconcile_quarantined(self, limit=20):
        # A pass takes the next `limit` quarantined rows after the previous pass's last one, wrapping around: rows that
        # stay quarantined keep their updated_at, so always taking the oldest ones starved every row behind them
        # (2026-10-21: 28 quarantined, the oldest 20 unresolvable).
        after = self._reconcile_cursor or (-1.0, '')
        rows = self.store.q("SELECT * FROM deliveries WHERE state='quarantined' AND (updated_at>? OR (updated_at=? AND delivery_id>?)) "
                            "ORDER BY updated_at, delivery_id LIMIT ?", (after[0], after[0], after[1], limit))
        if len(rows) < limit and self._reconcile_cursor is not None:
            seen = {dict(r).get('delivery_id') for r in rows}
            rows = list(rows) + [r for r in self.store.q("SELECT * FROM deliveries WHERE state='quarantined' "
                                 "ORDER BY updated_at, delivery_id LIMIT ?", (limit - len(rows),)) if dict(r).get('delivery_id') not in seen]
        last = dict(rows[-1]) if rows else None
        self._reconcile_cursor = (float(last.get('updated_at') or 0.0), str(last.get('delivery_id') or '')) if last else None
        if len(self._release_checked) > 4 * limit + 1000:
            self._release_checked.clear()
        status = None  # the gate's status, read once per pass when a release is considered
        for row in rows:
            d = dict(row)
            d["body"] = json.loads(d["body_json"])
            if d["action"] != "retain":
                continue
            try:
                bank, op, body = self._item(d,check_admission=False)
                rb = self.readback(bank, op, d, body["items"][0]["content"])
            except Exception:
                continue
            if rb["status"] == "completed":
                self.store.reconcile(d["delivery_id"], delivered=True, receipt=rb, reason="readback_completed")
                self.stats["reconciled"] += 1
            elif rb["status"] in ("failed", "cancelled") and d.get("attempts", 0) < getattr(self.store, "max_attempts", 5):
                if self.jobs:
                    try:barrier=self._prior_job_barrier(bank,d)
                    except Exception:barrier='delivery_prior_job_history_unverified'
                    checked=self._release_checked.get(d["delivery_id"])
                    due=checked is None or time.monotonic()-checked>=self.RELEASE_RECHECK_SECONDS
                    if barrier=='delivery_prior_job_outcome_unknown' and due:
                        self._release_checked[d["delivery_id"]]=time.monotonic()
                        if status is None:
                            try:status=self.gate_status() if self.gate_status else {}
                            except Exception:status={}
                        try:attempts=self._release_unknown(bank,d,status)
                        except Exception:attempts=None
                        if attempts:
                            self.store.reconcile(d["delivery_id"], delivered=False, reason=self.RELEASE_REASON,
                                                 receipt={'released_unknown_attempts': attempts})
                            self.stats["reconciled"] += 1
                            self.stats["released_unknown"] = self.stats.get("released_unknown", 0) + 1
                            continue
                    if barrier:
                        self.stats['last_error']='reconciliation_required:'+barrier
                        continue
                self.store.reconcile(d["delivery_id"], delivered=False, reason="operation_" + rb["status"] + "_retry")
                self.stats["reconciled"] += 1
            # Missing/pruned operations, partial failures and superseded documents are
            # not proof of non-delivery. Keep quarantined; never replay an old revision.
            elif rb["status"] in ("failed", "cancelled", "not_found", "superseded_or_mismatch"):
                self.stats["last_error"] = "reconciliation_required:" + rb["status"]

    # How often a worker looks for crash-loop dead letters.
    CRASH_REQUEUE_SECONDS = 600.0

    def requeue_crash_dead_letters(self, limit=5):
        """One more run for current retains dead-lettered only by worker crashes before dispatch.

        Only after this worker has acked a retain since it started (evidence the crash cause is gone), at most every
        CRASH_REQUEUE_SECONDS, once per row (Store.requeue_after_crashes), and only while the row is still the
        episode's current revision in this trust epoch - a superseded or deleted episode is never revived."""
        if not self.stats.get("acked") or self.epoch is None:
            return 0
        now = time.monotonic()
        if self._crash_requeue_at is not None and now - self._crash_requeue_at < self.CRASH_REQUEUE_SECONDS:
            return 0
        self._crash_requeue_at = now
        rows = self.store.q("SELECT delivery_id, document_id, body_json FROM deliveries WHERE state='deadletter' "
                            "AND action='retain' AND last_error='lease_expired_before_dispatch' AND dispatch_started_at IS NULL "
                            "AND delivery_id NOT IN (SELECT delivery_id FROM reconciliations WHERE "
                            "json_extract(detail_json, '$.reason')=?) ORDER BY updated_at LIMIT ?",
                            (self.store.CRASH_REQUEUE_REASON, limit))
        requeued = 0
        for row in rows:
            d = dict(row)
            try:
                meta = json.loads(d["body_json"]).get("metadata") or {}
            except ValueError:
                continue
            ep = self.store.episode(d["document_id"])
            if (not ep or ep["status"] != "current" or ep["revision"] != meta.get("revision")
                    or ep.get("trust_epoch_id") != self.epoch["epoch_id"] or meta.get("trust_epoch_id") != self.epoch["epoch_id"]):
                continue
            try:
                self.store.requeue_after_crashes(d["delivery_id"])
            except Exception:
                continue
            requeued += 1
            log.info(json.dumps({"event": "deadletter_requeued_after_crashes", "delivery": digest(d["delivery_id"])[:16]}))
        if requeued:
            self.stats["requeued_after_crashes"] = self.stats.get("requeued_after_crashes", 0) + requeued
        return requeued

    def redrive(self, delivery_id, note):
        """An operator's one more run for a quarantined or dead-lettered retain once the cause of its failures is fixed
        (ops/redrive_retain.py). Only when nothing can have been stored unseen: every attempt that reached Hindsight
        ended in a FAILED job (its operation stored nothing) - none unknown, running or completed - and the row is still
        its episode's current revision in this trust epoch."""
        row = self.store.delivery(delivery_id)
        if not row or row["action"] != "retain" or row["state"] not in ("quarantined", "deadletter"):
            raise ValueError("redrive_needs_a_quarantined_or_dead_lettered_retain")
        if self.jobs is None or self.epoch is None:
            raise ValueError("redrive_needs_the_job_ledger_and_trust_epoch")
        d = dict(row); d["body"] = json.loads(d["body_json"])
        meta = d["body"].get("metadata") or {}
        ep = self.store.episode(d["document_id"])
        if (not ep or ep["status"] != "current" or ep["revision"] != meta.get("revision")
                or ep.get("trust_epoch_id") != self.epoch["epoch_id"] or meta.get("trust_epoch_id") != self.epoch["epoch_id"]):
            raise ValueError("redrive_episode_not_current")
        bank = self._item(d, check_admission=False)[0]
        for attempt in range(1, d["attempts"] + 1):
            try:
                job = self.jobs.get(self._job_id(bank, delivery_id, attempt))
            except (KeyError, ValueError):
                continue  # this attempt never reached Hindsight
            if job["status"] != "FAILED":
                raise ValueError("redrive_attempt_%d_%s" % (attempt, str(job["status"]).lower()))
        self.store.redrive(delivery_id, note=note)

    # A stuck retain is looked at again by itself: most were stuck on infrastructure, not on anything about the document. Each round
    # is one more attempt, further apart each time, and never ends: what extraction cannot do stays covered by L1 and is said so.
    REDRIVE_EVERY_S = 600
    REDRIVE_FIRST_S = 1800
    REDRIVE_LONGEST_S = 86400
    REDRIVE_BATCH = 20

    def _redriven(self, delivery_id):
        return sum(1 for (detail,) in self.store.q("SELECT detail_json FROM reconciliations WHERE delivery_id=?", (delivery_id,))
                   if '"delivery-redrive"' in detail or '"auto-redrive"' in detail)

    def auto_redrive(self, now=None):
        """The delivery-redrive judgement, on a timer: redrive what stored nothing, retire what can only fail, hold anything else."""
        now = time.time() if now is None else now
        if self.jobs is None or now - self.__dict__.get('_redrive_at', 0) < self.REDRIVE_EVERY_S:
            return 0
        self._redrive_at = now
        from .delivery_redrive import judge
        epoch = self.store.trusted_epoch()
        if not epoch:
            return 0
        rows = self.store.q("SELECT * FROM deliveries WHERE action='retain' AND state IN ('quarantined','deadletter') ORDER BY updated_at LIMIT ?", (self.REDRIVE_BATCH * 5,))
        done = 0
        for row in rows:
            d = dict(row)
            spacing = min(self.REDRIVE_LONGEST_S, self.REDRIVE_FIRST_S * 2 ** self._redriven(d['delivery_id']))
            if now - d['updated_at'] < spacing:
                continue
            d['body'] = json.loads(d['body_json'])
            def operation(bank, item, attempt):
                _, body = self.hs.request('GET', bank_path(bank, '/operations/' + self._operation_id(bank, item, attempt)), allow=(200, 404))
                return (body or {}).get('status')
            try:
                action, why, release = judge(self.store, self.jobs, operation, d, epoch, self.h, now)
                if action == 'redrive':
                    self.store.release_and_redrive(d['delivery_id'], release, note='auto-redrive')
                elif action == 'retire':
                    self.store.retire_delivery(d['delivery_id'], why)
                else:
                    continue
            except Exception as exc:
                self.stats['last_redrive_error'] = f'{type(exc).__name__}:{str(exc)[:120]}'
                continue
            self.stats['auto_' + action] = self.stats.get('auto_' + action, 0) + 1
            done += 1
            if done >= self.REDRIVE_BATCH:
                break
        return done

    def run_once(self):
        self.reconcile_quarantined()
        self.auto_redrive()
        self.requeue_crash_dead_letters()
        claimed = self.store.claim(self.worker, lanes=None, limit=1, lease_seconds=self.d["lease_seconds"],
                                   order="priority")
        if not claimed:
            return None
        d = claimed[0]
        try:
            return self.deliver_one(d)
        except OwnerAdmissionDeferred as exc:
            self.stats['last_defer'] = str(exc)
            try:
                # Store checks its durable dispatch marker before refunding.
                # An ambiguous prior dispatch still quarantines this delivery.
                return self.store.fail(d['delivery_id'], d['lease_token'], str(exc), defer_only=True)
            except Exception:
                return 'lease_lost'
        except Exception as exc:
            self.stats["last_error"] = f"{type(exc).__name__}:{str(exc)[:120]}"
            try:
                return self.store.fail(d["delivery_id"], d["lease_token"], self.stats["last_error"])
            except Exception:
                return "lease_lost"
