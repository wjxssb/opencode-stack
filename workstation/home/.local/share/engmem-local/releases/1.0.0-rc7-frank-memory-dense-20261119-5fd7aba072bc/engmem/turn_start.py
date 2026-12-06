"""Turn-start snapshot admission (2026-10-19).

A recall reads the memory that capture committed before the current turn began. It never waits for capture of the
turn's own content (its user message, the model's output, its tool results): the model already has that content in
its context, and waiting for memory to persist it again only stalled recall. Before this, a session whose owner had
moved past the committed capture revision was LAGGING, and recall waited for capture (650 ms automatic, 5 s manual)
and then gave up: every first recall of a new session and most recalls right after a tool result.

Consistency boundary (snapshot isolation): turn N recalls memory committed up to the capture cursor; whatever the owner
appended after it becomes recallable once capture commits it, normally from turn N+1.

A session behind its owner is admitted at the committed revision only when everything after the cursor is a plain
continuation of the same history:
- the captured admission is CURRENT for the trusted epoch, privacy epoch and scope (a GAP, QUARANTINED or LAGGING
  admission stays denied; a raced first capture, which committed nothing, counts as not captured: _committed), and the owner snapshot is sound now: the trusted epoch, the same attested scope, no gap,
  privacy history complete, not deleted. The committed revision itself cannot be recomputed from a later snapshot: it
  covers the time of the owner's latest scope observation, which every journal entry renews;
- the journal after the cursor continues the committed head (hash chain); every mutation in it is a trusted upsert in
  the same scope: no deletion, and no revision of a message older than the latest user message committed at the
  cursor (a revision of history invalidates what memory holds of it; the current turn's own messages are revised as
  they stream and complete, which invalidates nothing the recall can return);
- nothing in the owner's privacy material is private (coordinator.privacy_of, exactly as capture judges it);
- a child or forked session (a subagent's, an inline review's) also needs every ancestor to pass the same journal
  rules from that ancestor's own committed cursor (2026-10-20: subagents recall since the parity rollout, and all 50
  of their recalls that day were denied; the parent, blocked on the subagent call, keeps appending, so capture never
  settles the lineage). An ancestor's journal after its cursor must continue its committed head, be trusted upserts in
  the same scope and hold nothing private; its own turn may stream, but a revision of one of its user messages (an
  edit or a revert) denies. Its captured material is not admitted by this check: a frame source from an ancestor keeps
  its own exact proof. A reader without a fold cache keeps the exact path for such sessions.
Anything else denies, and the caller falls back to the old bounded wait for capture. The same check runs again after
retrieval from the same cursor, with the same attested scope and epoch, so a deletion, privacy change, revision of
history or gap that lands during the recall withdraws the frame.

Secrets in the delta are not a reason to deny: capture redacts them in the delta's own records, which this recall does
not read, and a query that carries one is excluded by the router before any retrieval.

The frame is bound to the committed revision (for a session with nothing committed yet: the digest of its empty
prefix) and says so: snapshot "turn_start", as_of_journal_revision, and how many user turns the cursor is behind.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading

from . import epoch as E
from .admission import evaluate, revision
from .sources.owner import SUMMARY, SnapshotConsumer
from .store import digest

EMPTY_WATERMARK = {"journal_revision": 0}


class Privacy:
    """coordinator.privacy_of's private flag with a bounded memo by exact element bytes, as capture memoizes it: a long
    session's unchanged history is not re-parsed on every recall. Shared by the bridge's request threads."""

    LIMIT = 20_000

    def __init__(self, redactor):
        from .coordinator import privacy_of
        self._judge = lambda element, depth: bool(privacy_of(redactor, element, depth)[1])
        self._memo, self._lock = {}, threading.Lock()

    def __call__(self, element, depth, *, key=None):
        """``key``: the owner reader's identity of a cached message row (remote_owner.row_identity: session, row id,
        body sha256, metadata), which names the row's bytes exactly. Serializing and hashing every row for the memo
        lookup cost 15 ms per MB of session on every admission check (2026-10-24); a keyed row costs nothing."""
        from .coordinator import _privacy_elements
        from .sources.owner import PrivacyRef, privacy_items
        if key is not None:
            try:
                key = hashlib.sha256(b"row-identity/v1\0%d\0" % depth
                                     + json.dumps(key, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")).digest()
            except (TypeError, ValueError):
                key = None
        if key is None and isinstance(element, PrivacyRef):
            # A verified capture's originals: keyed by the capture's journal digest (see PrivacyRef).
            key = hashlib.sha256(b"privacy-ref/v1\0%d\0" % depth + element.digest.encode()).digest()
        elif key is None:
            try:
                key = hashlib.sha256(json.dumps([depth, element], sort_keys=True, ensure_ascii=False)
                                     .encode("utf-8", "surrogatepass")).digest()
            except (TypeError, ValueError):
                return self._judge(element, depth)
        with self._lock:
            known = self._memo.get(key)
        if known is not None:
            return known
        if isinstance(element, PrivacyRef):
            private = any(self._judge(part, at) for item, level in privacy_items(element, depth)
                          for part, at in _privacy_elements(item, level))
        else:
            private = self._judge(element, depth)
        with self._lock:
            while len(self._memo) >= self.LIMIT:
                self._memo.pop(next(iter(self._memo)))
            self._memo[key] = private
        return private


_HEX64 = re.compile(r'[0-9a-f]{64}')


def _recovered_key(element):
    """A recovered privacy item (sources.owner._privacy_material: a native file part, an admitted attachment or a full
    output) names its text by the sha256 and byte count of the bytes it was decoded from; the key is every other field
    with that digest, so the judge never re-serializes the text (full shell outputs run to megabytes)."""
    if (element.get('privacy_admission_required') is not True or not isinstance(element.get('text'), str)
            or not isinstance(element.get('sha256'), str) or not _HEX64.fullmatch(element['sha256'])
            or type(element.get('bytes')) is not int):
        return None
    return ['recovered', {k: v for k, v in element.items() if k not in ('text', 'content_bytes')}]


def judge_inputs(owner, private, sid, inputs):
    """Each privacy input's verdict, a cached message row (remote_owner.cached_row) by its reader identity and a
    recovered item by its content digest instead of their serialized bytes. ``owner`` is the bridge's reader
    (SessionAffineOwner routes the row to the reader of its tree); anything else, or a judge without ``key``, keeps
    the byte-keyed memo."""
    from .coordinator import _privacy_elements
    identify = getattr(owner, 'row_identity', None)
    for element, depth in _privacy_elements(inputs):
        hint = None
        if isinstance(element, dict):
            if identify is not None:
                try:
                    hint = identify(element, sid)
                except Exception:
                    hint = None
            if hint is None:
                hint = _recovered_key(element)
        yield private(element, depth, key=hint) if hint is not None else private(element, depth)


class TurnDelta(SnapshotConsumer):
    """The recalling session's journal material after the committed cursor (a session with ancestors keeps the exact
    path, so no other session's material is needed)."""

    def __init__(self, sid, after, private):
        super().__init__({sid: after})
        self.sid, self.after_revision, self.is_private = sid, after, private
        self.first, self.entries, self.private, self.mutations = None, 0, False, []

    def after(self, sid):
        return self.after_revision if sid == self.sid else float("inf")

    def entry(self, sid, entry):
        if sid != self.sid:
            return
        if self.first is None:
            self.first = entry.get("previous_sha256")
        self.entries += 1
        self.private = self.private or self.is_private(entry, 1)

    def recovered(self, sid, item):
        if sid == self.sid:
            self.private = self.private or self.is_private(item, 1)

    def mutation(self, sid, mutation):
        if sid == self.sid and (mutation.get("owner_proof") or {}).get("journal_revision", 0) > self.after_revision:
            self.mutations.append(mutation)


def _identity(snapshot):
    """What admission rests on apart from journal progress: the attested scope and the epoch, and for a child or forked
    session which ancestors it has with their attested scopes. The time of an observation (scope_observation.observed_at,
    renewed with every journal entry) is progress, not identity."""
    observed = lambda value: {k: v for k, v in (value.get("scope_observation") or {}).items() if k != "observed_at"}
    value = {"scope": observed(snapshot), "epoch": snapshot.get("epoch")}
    if snapshot.get("ancestors"):
        value["ancestors"] = [{"session_id": a.get("session_id"), "scope": observed(a)} for a in snapshot["ancestors"]]
    return digest(value)


def _revises(mutation):
    """An upsert of a row the journal already held: the owner verified its before-image (sources.owner._fold_entry)."""
    return mutation.get("prior_row_json") is not None or mutation.get("prior_source_hash") is not None


def _from_fold(owner, sid, after, snapshot, delta):
    """Deliver the session's journal after ``after`` from the reader's fold cache: the verified records the summary
    snapshot was folded from (sources.owner._Fold.window), in sources.owner._deliver's order. True when they reach
    from the cursor to exactly the snapshot's head. Otherwise nothing is delivered and the recall keeps the old wait:
    a cursor beyond the fold's recent window would cost a replay of the whole journal."""
    fold, head = owner._cached_fold(sid), snapshot["watermark"]
    records = fold.window(after) if fold is not None else None
    if records is None:
        return False
    records = [record for record in records if record[0] <= head["journal_revision"]]
    if ((records[-1][0] if records else after) != head["journal_revision"]
            or (records and records[-1][2].get("sha256") != head.get("journal_head_sha256"))):
        return False
    for _, _, entry, mutations, recovered in records:
        for mutation in mutations:
            delta.mutation(sid, mutation)
        delta.entry(sid, entry)
        for item in recovered:
            delta.recovered(sid, item)
    return True


def _committed(store, sid):
    """The captured admission and committed cursor of ``sid``. A LAGGING owner_changed_during_capture admission with no
    committed cursor is no snapshot: capture raced the owner before it ever committed (coordinator._sync writes it when
    no CURRENT commit is still current) and holds nothing of the session, exactly like a session capture has not reached
    yet, so it is judged from its empty prefix by the same rules. 2026-10-20: a running subagent's lineage revision
    includes its parent's watermark, which moves on every step of the call, so its first capture raced for minutes and
    this row denied every recall of the child meanwhile."""
    captured = store.admission(sid)
    stored, _ = store.stream("owner:" + sid)
    if (captured is not None and not stored and captured.get("state") == "LAGGING"
            and captured.get("reason") == "owner_changed_during_capture"):
        captured = None
    return captured, stored


def _ancestor(owner, store, private, ancestor, wanted, epoch):
    """None when one ancestor's journal after its own committed cursor is a plain continuation, else (state, reason).

    The same rules as for the recalling session (admission() below), from the ancestor's cursor and its head in this
    snapshot, except history: the ancestor's message rows are not in the summary, so only a revision of one of its user
    messages denies (its current turn streams while it waits for the child). Its captured material is not admitted by
    this; a frame source from it keeps its own exact proof."""
    asid = ancestor.get("session_id")
    if not isinstance(asid, str) or not asid:
        return "UNAVAILABLE", "turn_start_ancestor_unidentified"
    captured, stored = _committed(store, asid)
    if captured is not None:
        if captured.get("state") != "CURRENT":
            return captured.get("state") or "UNAVAILABLE", "turn_start_ancestor_not_current"
        if (captured.get("trust_epoch_id") != epoch["epoch_id"] or captured.get("privacy_epoch") != 2
                or captured.get("scope") != wanted):
            return "QUARANTINED", "turn_start_ancestor_binding_mismatch"
    if (captured is None) != (not stored):
        return "UNAVAILABLE", "turn_start_ancestor_cursor_admission_mismatch"
    cursor = dict(stored) if stored else dict(EMPTY_WATERMARK)
    after, head = cursor.get("journal_revision", 0), ancestor.get("watermark") or {}
    current = head.get("journal_revision")
    if type(after) is not int or after < 0 or type(current) is not int:
        return "UNAVAILABLE", "turn_start_ancestor_cursor_invalid"
    if current < after:
        return "UNAVAILABLE", "turn_start_ancestor_journal_regressed"
    if current == after and head.get("journal_head_sha256") != cursor.get("journal_head_sha256"):
        return "UNAVAILABLE", "turn_start_ancestor_journal_chain_broken"
    delta = TurnDelta(asid, after, private)
    if not _from_fold(owner, asid, after, {"watermark": head}, delta):
        return "LAGGING", "turn_start_ancestor_delta_not_cached"
    if current > after:
        if not delta.entries:
            return "UNAVAILABLE", "turn_start_ancestor_delta_missing"
        if cursor.get("journal_head_sha256") and delta.first != cursor["journal_head_sha256"]:
            return "UNAVAILABLE", "turn_start_ancestor_journal_chain_broken"
    created = set()
    for mutation in delta.mutations:
        if mutation.get("op") != "upsert":
            return "LAGGING", "turn_start_ancestor_delta_not_append_only"
        if mutation.get("trust_status") not in E.TRUSTED:
            return "LAGGING", "turn_start_ancestor_delta_untrusted"
        if (mutation.get("owner_proof") or {}).get("scope") != wanted:
            return "LAGGING", "turn_start_ancestor_delta_scope_changed"
        row = mutation.get("row") or {}
        mid = mutation.get("message_id") or row.get("id")
        if not _revises(mutation):
            created.add(mid)
        elif mid not in created and row.get("type") == "user":
            return "LAGGING", "turn_start_ancestor_history_revised"
    if delta.private:
        return "QUARANTINED", "private_conversation_lineage"
    return None


def admission(owner, store, private, sid, scope, epoch, *, cursor=None, identity=None, snapshot=None):
    """Turn-start admission for ``sid``: an allowed proof bound to the committed revision, or a denial with a reason.

    ``private(element, depth)`` judges one owner privacy input (``Privacy``). ``cursor``/``identity`` re-check a recall
    admitted earlier: the same committed cursor, the same non-journal owner identity, and everything after the cursor
    still a plain continuation.
    """
    from .coordinator import _privacy_elements

    def denied(state, reason):
        return {"allowed": False, "state": state, "reason": reason, "snapshot": "turn_start"}

    wanted = scope.as_dict() if hasattr(scope, "as_dict") else scope
    captured, stored = _committed(store, sid)
    if captured is not None:
        if captured.get("state") != "CURRENT":
            return denied(captured.get("state") or "UNAVAILABLE", captured.get("reason") or "capture_not_current")
        if (captured.get("trust_epoch_id") != epoch["epoch_id"] or captured.get("privacy_epoch") != 2
                or captured.get("scope") != wanted):
            return denied("QUARANTINED", "turn_start_captured_binding_mismatch")
    if cursor is None:
        # Capture commits the cursor and a CURRENT admission in one transaction; one without the other is no snapshot.
        if (captured is None) != (not stored):
            return denied("UNAVAILABLE", "turn_start_cursor_admission_mismatch")
        cursor = dict(stored) if stored else dict(EMPTY_WATERMARK)
    after = cursor.get("journal_revision", 0)
    if type(after) is not int or after < 0:
        return denied("UNAVAILABLE", "turn_start_cursor_invalid")
    delta = TurnDelta(sid, after, private)
    # An owner reader with a fold cache is read once, as the summary the bridge verifies (reused while the owner's
    # probe is unchanged); the delta then comes from the fold that summary was made from. Another consumer would make
    # the reader read every row again (0.5 s for a 4 MB session). A reader without a fold cache delivers the delta.
    folded = callable(getattr(owner, "_cached_fold", None))
    # ``snapshot``: the verified summary snapshot this recall just read for sid (its scope read before retrieval, or
    # its final scope read after it), from the same reader. 2026-10-20: an active large session was read again here,
    # each read a fresh material request (150-900 ms), up to four reads per recall. The delta still comes from the
    # fold that snapshot was made from (_from_fold stops at its head and checks its hash).
    try:
        if snapshot is None or not folded:
            snapshot = owner.snapshot(sid, SUMMARY if folded else delta)
    except Exception:
        return denied("UNAVAILABLE", "turn_start_owner_unavailable")
    if not isinstance(snapshot, dict):
        return denied("UNAVAILABLE", "turn_start_owner_unavailable")
    if snapshot.get("deleted"):
        return denied("QUARANTINED", "owner_session_deleted")
    sound = evaluate(snapshot, None, scope, trusted_epoch=epoch)
    if sound["state"] != "LAGGING":
        return denied(sound["state"], sound["reason"])
    lineage = snapshot.get("ancestors") or []
    if lineage and not folded:
        # An ancestor's journal after its cursor is checked from the fold the summary was made from (_ancestor).
        return denied("LAGGING", "turn_start_lineage_has_ancestors")
    if (snapshot.get("privacy_complete", snapshot.get("ancestry_privacy_complete")) is not True
            or not isinstance(snapshot.get("privacy_inputs"), list)):
        return denied("GAP", "owner_privacy_history_or_ancestry_gap")
    current = snapshot["watermark"]["journal_revision"]
    if current < after:
        return denied("UNAVAILABLE", "turn_start_journal_regressed")
    if identity is not None and _identity(snapshot) != identity:
        # Re-check after retrieval: only journal progress may have happened since the first check (capture may have
        # committed more of it meanwhile; the delta from the original cursor is checked again below).
        return denied("LAGGING", "turn_start_owner_identity_changed")
    if current == after and snapshot["watermark"].get("journal_head_sha256") != cursor.get("journal_head_sha256"):
        return denied("UNAVAILABLE", "turn_start_journal_chain_broken")
    if folded and not _from_fold(owner, sid, after, snapshot, delta):
        return denied("LAGGING", "turn_start_delta_not_cached")
    if current > after:
        if not delta.entries:
            return denied("UNAVAILABLE", "turn_start_delta_missing")
        if cursor.get("journal_head_sha256") and delta.first != cursor["journal_head_sha256"]:
            return denied("UNAVAILABLE", "turn_start_journal_chain_broken")
    created, revised, users = set(), [], set()
    for mutation in delta.mutations:
        if mutation.get("op") != "upsert":
            return denied("LAGGING", "turn_start_delta_not_append_only")
        if mutation.get("trust_status") not in E.TRUSTED:
            return denied("LAGGING", "turn_start_delta_untrusted")
        if (mutation.get("owner_proof") or {}).get("scope") != wanted:
            return denied("LAGGING", "turn_start_delta_scope_changed")
        row = mutation.get("row") or {}
        mid = mutation.get("message_id") or row.get("id")
        if not _revises(mutation):
            created.add(mid)
        elif mid not in created:
            revised.append(row)
        if row.get("type") == "user":
            users.add(mid)
    if revised:
        # The latest user message committed at the cursor opens the turn that may still be revised.
        floor = max((row["seq"] for row in snapshot.get("message_rows") or [] if isinstance(row, dict)
                     and row.get("type") == "user" and row.get("id") not in created and type(row.get("seq")) is int),
                    default=None)
        if floor is None or any(type(row.get("seq")) is not int or row["seq"] < floor for row in revised):
            return denied("LAGGING", "turn_start_history_revised")
    if delta.private or any(judge_inputs(owner, private, sid, snapshot["privacy_inputs"])):
        return denied("QUARANTINED", "private_conversation_lineage")
    for ancestor in lineage:
        refused = _ancestor(owner, store, private, ancestor, wanted, epoch)
        if refused is not None:
            return denied(*refused)
    bound = captured["owner_revision"] if captured is not None else revision({**snapshot, "watermark": dict(EMPTY_WATERMARK)})
    return {"allowed": True, "state": "CURRENT", "reason": "turn_start_snapshot", "snapshot": "turn_start",
            "owner_revision": bound, "privacy_epoch": 2, "scope": wanted,
            "as_of_journal_revision": after, "owner_journal_revision": current,
            "delta": {"entries": delta.entries, "mutations": len(delta.mutations), "user_messages": len(users),
                      "revised": len(revised)},
            # The current turn's own user message is expected after the cursor; more means capture is behind.
            "behind_turns": max(0, len(users) - 1),
            "cursor": dict(cursor), "identity": _identity(snapshot)}
