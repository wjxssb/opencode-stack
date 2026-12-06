"""Owner journal -> privacy -> canonical/outbox/admission in one local commit.

The owner remains authoritative. Recall reads a fresh owner snapshot before and
after providers; no wall-clock timestamp or current projection proves admission.
"""
from __future__ import annotations
import copy
import hashlib
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import threading
import time
from . import epoch as E
from .admission import evaluate, revision
from .canonical import SourceContext, normalize, iso_millis
from .episodes import closed_turns, compose
from .privacy import PRIVATE_BLOCK
from .scope import Scope, FIELDS
from .sources.execution import CodeOrigins, stated_origin
from .sources.opencode import archive_host_for, expand_message, tombstone_record
from .frame_lineage import frame_revision_sources, resolve as resolve_frame_sources
from .store import digest, scope_key, SCHEMA_VERSION


# Remote owner transport failures that say nothing about the owner's scope.
OWNER_UNREACHABLE={'remote_owner_unavailable','remote_owner_read_deadline','remote_owner_http_401',
    'remote_owner_http_502','remote_owner_http_503','remote_owner_http_504',
    # export protocol v2 (2026-10-20): the session moved between the responses of one read, every retry included —
    # it proves nothing about scope; the prior admission stays and the next cycle reads again
    'remote_owner_export_moved',
    # the process is stopping: the read was abandoned, nothing was learned about the session
    'remote_owner_cancelled'}
# Export failures that are a fact about THIS read of the material, not about the owner: admission is denied with the
# explicit, retryable reason (visible in memory health as INCOMPLETE), never a silent generic gap.
EXPORT_GAP_REASONS={'remote_owner_assembled_byte_budget':'owner_export_incomplete_byte_budget',
    # the owner's own per-session material budget (Core answers it as a 503 whose body names the code; the reader maps
    # it in sources.remote_owner.refusal_code): the same bounded-export fact as the reader's assembled budget
    'remote_owner_material_byte_budget':'owner_export_incomplete_byte_budget',
    'remote_owner_slice_integrity':'owner_export_incomplete_slice_integrity',
    'remote_owner_slice_invalid':'owner_export_incomplete_slice_invalid',
    'remote_owner_rows_page_invalid':'owner_export_incomplete_rows_page',
    'remote_owner_stub_invalid':'owner_export_incomplete_stub'}
# Gap reasons that are re-read under capture's scope-gap backoff (bounded exponential, or at once on activity) instead
# of every cycle: a negative scope attestation, and a session whose material exceeds an export byte budget (it stays
# over the budget until the session changes).
BACKOFF_GAP_REASONS={'owner_scope_unavailable','owner_export_incomplete_byte_budget'}
# Incremental projection (.21): the snapshot's gap codes name the projection state outright.
# The admission reason then says WHY a session waits (health lists it; the repair sweep acts on it).
PROJECTION_REASONS={'owner_projection_budget':'PROJECTION_INCOMPLETE:recorder_budget_era',
    'owner_projection_unattested':'PROJECTION_INCOMPLETE:awaiting_reset',
    'owner_projection_divergence':'PROJECTION_FAILED:divergence',
    'owner_projection_digest_mismatch':'PROJECTION_FAILED:digest_mismatch',
    'owner_projection_page_invalid':'PROJECTION_FAILED:page_invalid',
    'owner_projection_placeholder_unresolved':'PROJECTION_INCOMPLETE:placeholder_unresolved',
    'owner_projection_outside_journal':'PROJECTION_INCOMPLETE:outside_journal'}


def projection_reason(snapshot):
    """The first projection gap's explicit reason, else None."""
    for gap in (snapshot or {}).get('gaps') or []:
        reason = PROJECTION_REASONS.get(gap.get('code') if isinstance(gap, dict) else None)
        if reason:
            return reason
    return None


class OwnerUnreachable(RuntimeError):
    """The remote owner did not answer; no scope decision was made."""


class OwnerRevisionPending(OwnerUnreachable):
    """The owner is in the middle of a change it journals in two steps; nothing about the session is wrong yet."""


# Snapshot gaps that mean "a change is still being journaled", not "history is missing": an ACP compaction journals
# its intent, writes its manifest, then journals its completion; between the steps the intent is open and the history
# check of the captures before it may not bind.
# Capture keeps the session's prior verified admission (nothing withdrawn) and reads it again next cycle; a condition
# that lasts PENDING_GAP_S is a real gap (owner_revision_pending_expired:<code>). Recall is unaffected: the bridge
# judges its own fresh snapshot and refuses any gap.
PENDING_GAPS={'owner_acp_coverage_intent_unresolved','acp_cas_history_not_bound'}
PENDING_GAP_S=600


def transient_class(reason):
    """What an unfinished owner read was: read_timeout, revision_pending, owner_refused, unexpected_error or
    temporarily_unavailable."""
    reason=str(reason)
    if reason=='remote_owner_read_deadline':return 'read_timeout'
    if reason.startswith('owner_revision_pending') or reason in ('remote_owner_export_moved','remote_owner_http_409'):return 'revision_pending'
    if reason.startswith('unexpected:'):return 'unexpected_error'
    if reason.startswith('remote_owner_http_4'):return 'owner_refused'
    return 'temporarily_unavailable'


def export_fact(exc):
    """The scope or material fact a failed remote export states about the session, or None when it states nothing.

    A fact is a code the reader raised for the session itself: a negative scope attestation
    (remote_owner_scope_unavailable / _invalid), a projection or pending state, a bounded or malformed export
    (EXPORT_GAP_REASONS), an integrity failure of its material. An HTTP status from the owner (it refused or could not
    answer this request: 409 owner_material_generation_changed when the session moved between the responses of one
    read, 503 owner_artifact_structure_invalid under load), a transport failure or an exception of another type says
    nothing about the session: the prior admission stays and the session is read again next cycle, exactly like the
    503s already in OWNER_UNREACHABLE. 2026-10-24: 321 HTTP 409 and 4081 HTTP 503 refusals in two days; each 409 that
    reached the coordinator was mapped to owner_scope_unavailable and withdrew a CURRENT session to GAP, and the bridge
    then denied every recall of it from the settled denial until the scope-gap backoff retried (209 recalls of one
    active session in two hours).
    """
    from .sources.owner import OwnerExportError
    if not isinstance(exc,OwnerExportError):return None
    code=str(exc)
    if code in OWNER_UNREACHABLE or code.startswith('remote_owner_http_'):return None
    return code


def unreachable_code(exc):
    """What an owner read that finished nothing is reported as: the reader's own code, or the exception type alone
    (an unexpected exception's message may quote owner data)."""
    from .sources.owner import OwnerExportError
    return str(exc) if isinstance(exc,OwnerExportError) else 'unexpected:'+type(exc).__name__


def pending_gap(snapshot):
    """The first gap code when every gap of the snapshot (and its ancestors) is a pending one, else None."""
    gaps=[*((snapshot or {}).get('gaps') or []),*[g for a in (snapshot or {}).get('ancestors') or [] for g in a.get('gaps') or []]]
    codes=[g.get('code') if isinstance(g,dict) else None for g in gaps]
    # Only an open intent makes it a change in progress: a history that cannot bind without one (a compression
    # journaled with no ACP coverage, a missing CAS file) is a gap at once.
    pending=codes and all(code in PENDING_GAPS for code in codes) and 'owner_acp_coverage_intent_unresolved' in codes
    return 'owner_acp_coverage_intent_unresolved' if pending else None


def configured_epoch(cfg):
    value=cfg.get('trusted_memory_epoch')
    return E.validate(value) if isinstance(value,dict) else E.load(value) if value else None


def configured_owner_reader(cfg):
    """Only deployment configuration can name the owner DB and CAS helper."""
    from .sources.owner import OwnerSnapshotReader, ACPReader
    owner=cfg['opencode']; export=owner.get('owner_export') or {}
    if 'remote_owner' in owner:
        from .sources.remote_owner import RemoteOwnerReader
        if export.get('acp') or export.get('output_root'):
            raise ValueError('remote_owner_cannot_use_local_owner_material_paths')
        remote = owner['remote_owner']
        if not isinstance(remote,dict) or not isinstance(remote.get('identity'),dict):
            raise ValueError('remote_owner_identity_required')
        # A measured cold material page took 18.5 s. Background capture must
        # finish it; recall/code wrappers still enforce their shorter absolute deadlines.
        return RemoteOwnerReader.from_registry(owner['registry'], timeout=27,
            expected_identity=remote['identity'], epoch=configured_epoch(cfg),continuation=remote.get('continuation'))
    acp=export.get('acp'); helper=None
    if acp:
        helper=ACPReader(acp['executable'],acp['helper'],acp['root'],
            helper_sha256=acp['helper_sha256'],maximum=acp.get('maximum',32*1024*1024),
            executable_sha256=acp['executable_sha256'])
    guard=None
    if export.get('runtime_guard'):
        from .sources.local_runtime import LocalRuntimeGuard
        guard=LocalRuntimeGuard(cfg,configured_epoch(cfg))
    return OwnerSnapshotReader(owner['db'],epoch=configured_epoch(cfg),
        output_root=export.get('output_root'),acp_reader=helper,runtime_guard=guard)


def _strings(value):
    if isinstance(value,str):yield value
    elif isinstance(value,dict):
        for item in value.values():yield from _strings(item)
    elif isinstance(value,list):
        for item in value:yield from _strings(item)


def _privacy_tree(value, depth=0):
    # Deleted before-images are serialized owner rows. Parse them transiently
    # so structured credentials and a leading /private flag stay visible.
    if depth > 64:raise ValueError('owner_privacy_structure_depth')
    if isinstance(value,dict):return {k:_privacy_tree(v,depth+1) for k,v in value.items()}
    if isinstance(value,list):return [_privacy_tree(v,depth+1) for v in value]
    if isinstance(value,str) and value.lstrip().startswith(('{','[')):
        try:parsed=json.loads(value)
        except ValueError:return value
        if isinstance(parsed,(dict,list)):return _privacy_tree(parsed,depth+1)
    return value


def memo_code():
    """What a kept memo's content depends on besides the journal: a change here means reading the journal again."""
    return hashlib.sha256((Path(__file__).parent/'privacy.py').read_bytes()+b'\0fold-memo-fields/v3').hexdigest()


def _privacy_elements(value, depth=0):
    """Top-level list items with their original depth.

    Learning a secret lexicon, private-metadata and private-marker detection
    over a list each equal the union (any) over its items, so each item can be
    computed once for its exact bytes.
    """
    if isinstance(value,list):
        for item in value:yield from _privacy_elements(item,depth+1)
    else:yield value,depth


PRIVACY_MEMO_LIMIT=50_000
# A session's whole record set is composed again at most this often while it stays active (see Coordinator._compose_from).
FULL_COMPOSE_S=3600
# Row bytes of not yet committed mutations a fold memo may hold for a denied session.
PENDING_FOLD_BYTES=16*1024*1024


class _SyncConsumer:
    """One sync's view of newly verified journal material (see sources.owner.SnapshotConsumer).

    Learns the privacy of every delivered entry and recovered item per session,
    takes the manual recall inputs of the session's mutations up to the committed
    cursor, and keeps its mutations after it for normalization, in journal order.
    """
    def __init__(self,coordinator,sid,since,after,info,scope):
        self.coordinator,self.sid,self.since,self.after_revision=coordinator,sid,dict(since),after
        self.info,self.scope=info,scope
        self.secrets,self.private,self.first={},{},{}
        self.manual,self.mutations=set(),[]
        # (journal revision, source ids) of the session's runtime frames, in the order they arrive.
        self.frames=[]
        # Core's obligation transitions after the committed cursor (decision 2, 2026-10-19): indexed read-only.
        self.obligations=[]

    def after(self,sid):
        return self.since.get(sid,0)

    def _learn(self,sid,element):
        secrets,flag=self.coordinator._privacy_of(element,1)
        self.secrets.setdefault(sid,set()).update(secrets)
        self.private[sid]=self.private.get(sid,False) or flag

    def entry(self,sid,entry):
        self.first.setdefault(sid,entry.get('previous_sha256'))
        self._learn(sid,entry)
        if sid==self.sid:
            cited=frame_revision_sources(entry.get('frame_revision'))
            if cited:self.frames.append((entry.get('revision') or 0,cited))
        if (sid==self.sid and entry.get('event_type')=='session.obligation.recorded'
                and type(entry.get('revision')) is int and entry['revision']>self.after_revision):
            self.obligations.append(entry)

    def recovered(self,sid,item):
        self._learn(sid,item)

    def row_verdict(self,sid,verdict):
        """A message row's privacy verdict on a lean read, as if the row were among the snapshot's privacy inputs."""
        secrets,flag=verdict
        self.secrets.setdefault(sid,set()).update(secrets)
        self.private[sid]=self.private.get(sid,False) or flag

    def mutation(self,sid,mutation):
        if sid!=self.sid:return
        if mutation['owner_proof'].get('journal_revision',0)>self.after_revision:
            self.mutations.append(mutation);return
        # Replay the historical native tool results in journal order so later
        # calls never alter the lineage of an earlier revision.
        if mutation.get('op')=='upsert' and mutation.get('row') and mutation.get('trust_status') in E.TRUSTED:
            from .sources.owner import projected_message
            older,_=expand_message(projected_message(mutation['row']),self.info,recorded_at=datetime.now(timezone.utc).isoformat(),
                archive_host=archive_host_for(self.scope),media_archive=self.coordinator.media_archive)
            for raw in older:self.manual.update(self.coordinator._manual_recall_inputs(raw,self.sid,self.scope))


def privacy_of(redactor, element, depth):
    """(learned secret values, private) of one owner privacy input: a pure function of the element's bytes and the
    redaction policy. Capture and the bridge's turn-start admission both judge privacy with it, identically."""
    tree=_privacy_tree(element,depth)
    lexicon=redactor.scoped();lexicon.learn(tree)
    return (frozenset(lexicon._known_secrets),
            _private_metadata(tree) or any(lexicon.private_message(s) or PRIVATE_BLOCK.search(s) for s in _strings(tree)))


def owner_reference(epoch_id, ref):
    if isinstance(ref,str):return ref
    if isinstance(ref,dict) and all(ref.get(k) for k in ('session_id','message_id','source_hash')):
        return ':'.join(['owner',epoch_id,ref['session_id'],ref['message_id'],ref['source_hash']])
    raise ValueError('owner_derived_reference_unresolved')


def _private_metadata(value):
    if isinstance(value,dict):
        if (value.get('private') is True or value.get('memory_exclude') is True
                or value.get('privacy')=='private' or value.get('visibility')=='private'):
            return True
        return any(_private_metadata(v) for v in value.values())
    return isinstance(value,list) and any(_private_metadata(v) for v in value)


class Coordinator:
    def __init__(self,cfg,store,reader,redactor):
        self.cfg,self.store,self.reader,self.redactor=cfg,store,reader,redactor
        # Capture sets the server's archive resolver (OpenCodeAPI.media_archive); see sources.opencode._media_refs.
        self.media_archive=None
        self.epoch=configured_epoch(cfg)
        if not self.epoch:raise ValueError('qualified_owner_epoch_required')
        if self.epoch['hindsight_namespace']!=cfg['hindsight']['service_instance_id']:
            raise ValueError('epoch_engine_namespace_mismatch')
        if self.epoch['privacy_policy']!=redactor.policy_version or self.epoch['schema_version']!=SCHEMA_VERSION:
            raise ValueError('epoch_privacy_or_schema_mismatch')
        store.bind_trusted_epoch(self.epoch)
        if getattr(reader,'remote',False):
            # Capture uses no parsed row: a whole session's held 2.8 GB at peak (2026-11-05).
            reader.lean_rows=True
            reader.row_judge=self._row_verdict
        self.lock=threading.Lock()
        self._cycle_scopes=None
        self._admitted={}
        self._settled_denials={}
        # Per owner privacy input (by exact canonical bytes): its learned secret
        # values and private flag. Process memory only, never serialized.
        self._privacy_memo={}
        # Per owner session, the journal folded by committed syncs: its revision and
        # head sha, the learned secrets and private flag of every entry up to it, and
        # (for the captured session) the manual recall inputs of its mutations.
        # Process memory only; a restart replays each journal once.
        self._fold_memo={}
        # Where the last sync's time went: reading the owner, normalizing, committing (capture's slow-sync log).
        self.sync_phases={}

    def _row_verdict(self,element,depth):
        # By the row's identity on the reader, so not through _privacy_memo, whose key is the whole row serialized. A capture's
        # originals go item by item, as they do from a snapshot's privacy inputs.
        from .sources.owner import PrivacyRef
        if isinstance(element,PrivacyRef):return self._privacy_of(element,depth)
        return privacy_of(self.redactor,element,depth)

    def _checkpoints(self):
        return getattr(self.reader,'checkpoints',None)

    def _restore_commit(self,sid):
        """After a restart: what a CURRENT commit recorded, as _sync records it in memory, and the journal already folded.
        The probe it holds was read before that commit's snapshot, so _unchanged() judges it as it judged the one in memory.

        Planning and sync() restore it before anything reads the owner, so the session keeps its place: its probe covers
        the ancestors the commit recorded, its periodic replay is due full_resync_seconds after that commit, and its scope
        counts as observed when the commit was made (later unchanged observations are not stored, so its rotation turn
        comes no later than before the restart). 2026-11-08: restored only inside sync(), after its scope read, all 833
        CURRENT sessions were urgent after a restart and each scope read was a full owner snapshot (8-35 MB) that found
        nothing changed: a 7.4 min first cycle. Looked up once per process; this process's own commits are recorded by
        _sync."""
        if sid in self._admitted or not getattr(self.reader,'remote',False):return
        looked=self.__dict__.setdefault('_commits_looked_up',set())
        if sid in looked:return
        _,state=self.store.stream('owner:'+sid)
        prior=self.store.admission(sid)
        looked.add(sid)
        if (isinstance(state.get('owner_probe'),str) and state.get('epoch_id')==self.epoch['epoch_id']
                and prior and prior['state']=='CURRENT' and prior.get('trust_epoch_id')==self.epoch['epoch_id']
                and prior['scope'].get('account_id')==self.cfg['account_id']):
            at=time.monotonic()-max(0.0,time.time()-prior['updated_at'])
            self._admitted[sid]={'probe':state['owner_probe'],'at':at,'updated_at':prior['updated_at'],
                                 'ancestors':[a for a in state.get('ancestors') or [] if isinstance(a,str)]}
            self.__dict__.setdefault('_scope_seen',{}).setdefault(sid,at)

    def _restore_memo(self,sid):
        store=self._checkpoints()
        if store is None or sid in self._fold_memo:return
        bundle=store.load_memo(sid,memo_code())
        if not isinstance(bundle,dict):return
        for owner,value in bundle.items():
            if owner=='rows':
                self.reader.restore_row_memos(value)
            elif owner not in self._fold_memo:self._fold_memo[owner]={**value,'restored':True}

    def _forget_checkpoint(self,sid):
        """A session that may not be remembered leaves what was kept of it on disk."""
        store=self._checkpoints()
        if store is not None:store.discard(sid)
        self._fold_memo.pop(sid,None)

    def _denied(self,sid,scope,snapshot,state,reason,counts=None):
        counts=counts or {'RAW_SEEN':len((snapshot or {}).get('mutations') or []),
                         'QUARANTINED':len((snapshot or {}).get('mutations') or [])}
        with self.store.tx() as db:
            known_revision=revision(snapshot) if snapshot and snapshot.get('watermark') and snapshot.get('scope_observation') else ''
            self.store.set_admission(db,sid,scope.as_dict(),known_revision,2,
                 state,reason,counts,trust_epoch_id=self.epoch['epoch_id'])
            self.store.add_gap(db,'owner:'+sid,{'code':reason,'state':state,'epoch_id':self.epoch['epoch_id']})
        return {'state':state,'reason':reason,'allowed':False}

    def sync(self,sid,directory,*,allow_periodic=True):
        with self.lock:
            self._sync_probe=None;self._sync_fold=None
            result=self._sync(sid,directory,allow_periodic=allow_periodic)
            if self._sync_fold and result.get('path')!='replayed':
                # A denied sync still verified the journal: keep it, so the next sync folds only what is new.
                self._remember_fold(*self._sync_fold,committed=False)
            probe=self._sync_probe
            if result.get('state') in ('GAP','QUARANTINED') and result.get('path') not in ('denial_unchanged','legacy_quarantined'):
                prior=self.store.admission(sid)
                # Only a denial computed from the probe read before its snapshot is
                # reusable; any later owner write changes the probe.
                if probe is not None and prior and prior['state']==result['state']:
                    self._settled_denials[sid]={'probe':probe,'at':time.monotonic(),'state':prior['state'],
                                                'reason':prior['reason'],'updated_at':prior['updated_at']}
            elif result.get('path')!='denial_unchanged':self._settled_denials.pop(sid,None)  # legacy keeps its own cheap path
            return result

    def _settled_denial(self,sid,scope,probe):
        """Reuse an unchanged GAP/QUARANTINED decision without replaying history.

        Same owner probe, the same persisted denial and a periodic full replay
        bound; denial never depends on other sessions' tombstones.
        """
        known=self._settled_denials.get(sid)
        if (probe is None or not known or known['probe']!=probe
                or time.monotonic()-known['at']>self.cfg['capture'].get('full_resync_seconds',30)):return None
        prior=self.store.admission(sid)
        if (not prior or prior['state']!=known['state'] or prior['reason']!=known['reason'] or prior['updated_at']!=known['updated_at']
                or prior.get('trust_epoch_id')!=self.epoch['epoch_id'] or prior['scope']!=scope.as_dict()):return None
        return {'state':prior['state'],'reason':prior['reason'],'allowed':False,'path':'denial_unchanged'}

    def _scope(self,directory,sid):
        """One git scope observation per directory per capture cycle (each is three git processes)."""
        from .scope import resolve
        adapter=getattr(self.reader,'scope_for',None)
        if getattr(self.reader,'remote',False):
            from .sources.owner import OwnerExportError
            # Re-observe an unchanged committed scope with the owner's fresh
            # filesystem attestation and the exact complete-lineage probe. The
            # existing CURRENT-commit/tombstone test still decides whether replay
            # can be skipped. A changed/missing signal or an older owner takes
            # the full journal path, and periodic replay remains unchanged.
            known = self._admitted.get(sid)
            point = getattr(type(self.reader), '_probe_rows', None)
            rows = None
            if callable(point):
                try:
                    with self.reader._remote_lock:
                        rows = point(self.reader, [sid, *(known['ancestors'] if known else [])])
                except Exception:
                    pass
            # A fresh negative filesystem attestation already rules out the
            # exact scope verifier. Do not transfer megabytes of an invalid
            # historical journal just to reach that same denial. Missing flags
            # (old owners) and unavailable probes keep the full verification path.
            if rows and any(row.get('scope_current') is False for row in rows):
                self._scope_probe_denied = self.__dict__.get('_scope_probe_denied', 0) + 1
                raise OwnerExportError('remote_owner_scope_unavailable')
            if known and rows:
                prior = self.store.admission(sid)
                if (prior and all(row.get('scope_current') is True for row in rows)
                        and (rows[0].get('session') or {}).get('directory') == directory):
                    scope = Scope(**prior['scope'], project_label=prior['scope']['project_id'])
                    probe = _probe_digest([_probe_row(row) for row in rows])
                    if self._unchanged(sid, scope, probe, check_age=False):
                        self._scope_probe_reused = self.__dict__.get('_scope_probe_reused', 0) + 1
                        return scope
            return adapter(self.cfg['account_id'],directory,sid)
        observe=lambda:adapter(self.cfg['account_id'],directory,sid) if adapter else resolve(self.cfg['account_id'],directory)
        memo=getattr(self,'_cycle_scopes',None)
        if memo is None:return observe()
        if directory not in memo:memo[directory]=observe()
        return memo[directory]

    def _revision_pending(self,sid,code):
        """A session mid-change (see PENDING_GAPS): keep its prior admission and read it again, until PENDING_GAP_S."""
        pending=self.__dict__.setdefault('_pending',{})
        first=pending.setdefault(sid,time.monotonic())
        if time.monotonic()-first<PENDING_GAP_S:
            raise OwnerRevisionPending('owner_revision_pending:'+str(code))
        pending.pop(sid,None)
        return self._scope_unavailable(sid,reason='owner_revision_pending_expired:'+str(code))

    def _export_denied(self,sid,fact):
        """The admission a failed remote export decides when it states a fact about the session (export_fact)."""
        reason=EXPORT_GAP_REASONS.get(fact,'owner_scope_unavailable')
        if fact.startswith('remote_owner_scope_projection:'):
            reason=PROJECTION_REASONS.get(fact.split(':',1)[1],'PROJECTION_INCOMPLETE:unspecified')
        return self._scope_unavailable(sid,reason=reason,code=fact)

    def _scope_unavailable(self,sid,reason='owner_scope_unavailable',code=None):
        """Withdraw prior material when fresh remote scope cannot be established.

        An old scope is usable only for deletion in this bank's bound epoch;
        it can never grant new capture or delivery admission. An owner that
        does not answer at all (restart, SSH link down) proves nothing about
        scope: raise instead, keep the prior admission and retry next cycle.
        Recall stays fenced by the bridge's own fresh owner snapshot.
        ``code`` is the reader's own error code behind ``reason`` (logged, so a gap can be attributed).
        """
        try:self.reader._identity()
        except Exception as exc:
            if str(exc) in OWNER_UNREACHABLE:raise OwnerUnreachable(str(exc)) from None
        prior=self.store.admission(sid)
        bound=bool(prior and prior.get('trust_epoch_id')==self.epoch['epoch_id']
                   and prior['scope'].get('account_id')==self.cfg['account_id'])
        stream='owner:'+sid
        known=bool(self.store.q("SELECT 1 FROM gaps WHERE stream_id=? AND code=? AND state='open'",(stream,reason)))
        # The same gap, met again after reconcile settled its row as nothing capture can act on (a session from before
        # T0, a directory that is gone) while that still holds: one gap, not a new occurrence an hour (2026-11-12:
        # 85,000 rows for 1,800 sessions, and a journal line each time for a session never admitted).
        settled=not known and self._gap_settled(sid,stream,reason)
        if (bound and prior['state']=='GAP' and prior['reason']==reason) or (not bound and (known or settled)):
            if not known and not settled:
                # Reconciliation may have closed an earlier occurrence while
                # admission stayed fenced. Record the new refusal without
                # another withdrawal, delivery delete or admission timestamp.
                with self.store.tx() as db:
                    self.store.add_gap(db,stream,{'code':reason,'state':'GAP','epoch_id':self.epoch['epoch_id']})
            # Already withdrawn for this very reason in this epoch, or never admitted here and this gap already on
            # record: the scope-gap backoff re-probed the session and the owner answered the same. Withdrawing again
            # re-enqueued a delete delivery for every already deleted episode and rewrote updated_at, which the settled
            # denial keys on (2026-10-24: 1202 GAP->GAP withdrawals in two days against 16 real ones, 3652 repeats for
            # sessions never admitted). Nothing changes; the gap row stands as it is (open, or resolved by reconcile).
            self._admitted.pop(sid,None)
            self._settled_denials.pop(sid,None)
            return {'allowed':False,'state':'GAP','reason':reason}
        with self.store.tx() as db:
            if bound:
                scope=Scope(**prior['scope'])
                self._withdraw(db,sid,scope,reason)
                self.store.set_admission(db,sid,scope.as_dict(),prior['owner_revision'],2,
                    'GAP',reason,trust_epoch_id=self.epoch['epoch_id'])
            self.store.add_gap(db,stream,{'code':reason,'state':'GAP','epoch_id':self.epoch['epoch_id']})
        self._admitted.pop(sid,None)
        self._settled_denials.pop(sid,None)
        import logging
        logging.getLogger('engmem.capture').info(json.dumps({'event':'capture_gap','session':digest(sid)[:16],'reason':reason,
            'code':code,'prior':(prior or {}).get('state')}))
        return {'allowed':False,'state':'GAP','reason':reason}

    def _gap_settled(self,sid,stream,reason):
        """True when the newest row of this gap was resolved by capture's reconcile for a reason that still holds."""
        rows=self.store.q("SELECT resolution_json FROM gaps WHERE stream_id=? AND code=? AND state='resolved' "
                          "ORDER BY updated_at DESC, created_at DESC LIMIT 1",(stream,reason))
        try:resolution=json.loads(rows[0][0]) if rows else None
        except (TypeError,ValueError):resolution=None
        if (not isinstance(resolution,dict) or resolution.get('by')!='capture_reconcile'
                or resolution.get('epoch_id')!=self.epoch['epoch_id']):return False
        if resolution.get('reason')=='legacy_before_epoch':return True  # a creation time does not change within an epoch
        if resolution.get('reason')=='scope_directory_absent':
            synced=self.__dict__.get('_sync_directory') or (None,None)
            directory=synced[1] if synced[0]==sid else (self.store.session(sid) or {}).get('directory')
            return isinstance(directory,str) and bool(directory) and not os.path.isdir(directory)
        return False

    def _privacy_of(self,element,depth):
        """(learned secret values, private) of one owner privacy input.

        A pure function of the element's bytes; a long session's unchanged
        history is not re-parsed and re-learned on every capture.
        """
        from .sources.owner import PrivacyRef,privacy_items
        if isinstance(element,PrivacyRef):
            # A verified capture's originals: keyed by the capture's journal digest, judged item by item on a miss.
            key=hashlib.sha256(b'privacy-ref/v1\0%d\0' % depth + element.digest.encode()).digest()
        else:
            try:key=hashlib.sha256(json.dumps([depth,element],sort_keys=True,ensure_ascii=False).encode('utf-8','surrogatepass')).digest()
            except (TypeError,ValueError):key=None
        memo=getattr(self,'_privacy_memo',None)
        if key is not None and memo is not None and key in memo:return memo[key]
        if isinstance(element,PrivacyRef):
            secrets,private=set(),False
            for item,level in privacy_items(element,depth):
                for part,at in _privacy_elements(item,level):
                    found,flag=privacy_of(self.redactor,part,at);secrets|=found;private=private or flag
            result=(frozenset(secrets),private)
        else:result=privacy_of(self.redactor,element,depth)
        if key is not None and memo is not None:
            while len(memo)>=PRIVACY_MEMO_LIMIT:memo.pop(next(iter(memo)))
            memo[key]=result
        return result

    def capture_schedule(self,sid,directory):
        """Choose replay order without advancing or granting admission.

        Only a matching probe and the exact prior CURRENT commit can wait for
        a periodic turn. Actual owner, scope, privacy, admission or deletion
        changes always take the urgent path. sync() checks these again, so an
        owner write after scheduling cannot be mistaken for an unchanged input.

        A remote owner's scope is a full owner snapshot of the session (0.3 s
        median, up to 8 s over the link; 2026-10-18), so for it the probe alone
        schedules: an unchanged session reports when its scope was last
        observed and capture re-observes it in a bounded rotation, where sync()
        compares scope itself and still replays or withdraws on a change. After
        a restart the session's last CURRENT commit is restored first
        (_restore_commit), so an unchanged one is scheduled as it was before.
        """
        with self.lock:
            self._restore_commit(sid)
            if getattr(self.reader,'remote',False):
                planned=(self.__dict__.get('_cycle_probes') or {}).get(sid)
                probe=planned if planned is not None else self._probe(sid)
                if not self._unchanged(sid,None,probe,check_age=False):
                    return self._settled_priority(sid,probe) or {'priority':'urgent','last_replay_at':None}
                return self._unchanged_priority(sid)
            try:scope=self._scope(directory,sid)
            except Exception:return {'priority':'urgent','last_replay_at':None}
            probe=self._probe(sid)
            if not self._unchanged(sid,scope,probe,check_age=False):
                return self._settled_priority(sid,probe) or {'priority':'urgent','last_replay_at':None}
            return self._unchanged_priority(sid)

    def _settled_priority(self,sid,probe):
        """An unchanged settled denial (GAP/QUARANTINED) is not urgent: it waits for a change in its probe or for the
        full_resync bound, as an unchanged CURRENT commit does. 2026-11-08: eight quarantined sessions were urgent in
        every 2 s cycle (195,553 denial_unchanged syncs in 27,732 cycles); for a remote owner each re-read the
        session's scope as a full owner snapshot, about 220 MB/s through capture. sync() still re-checks the
        persisted denial before reusing it, and a scope change is seen on the session's rotation turn or at the
        bound."""
        known=self._settled_denials.get(sid)
        if (probe is None or not known or known['probe']!=probe
                or time.monotonic()-known['at']>self.cfg['capture'].get('full_resync_seconds',30)):return None
        return {'priority':'unchanged','last_replay_at':known['at'],
                'scope_seen_at':self.__dict__.get('_scope_seen',{}).get(sid)}

    def _unchanged_priority(self,sid):
        at=self._admitted[sid]['at']
        priority=('periodic' if time.monotonic()-at>self.cfg['capture'].get('full_resync_seconds',30)
                  else 'unchanged')
        return {'priority':priority,'last_replay_at':at,'scope_seen_at':self.__dict__.get('_scope_seen',{}).get(sid)}

    def _scope_observed(self,sid):
        self.__dict__.setdefault('_scope_seen',{})[sid]=time.monotonic()

    def prefetch_probes(self,sids):
        """One owner probe request per 256 sessions for a capture cycle's planning (remote owner only).

        Planning probed every session in its own round trip over the link: 1.3-5.5 s of a 3-6 s cycle (shadow
        2026-10-18). The batch carries the same per-session rows the single probe digests, so each session's
        digest is identical (40/40 on production). It serves scheduling only: capture clears it before any
        sync, and sync() still reads its own probe before its snapshot. Any failure leaves the single probes.
        """
        self._cycle_probes=None
        reader=self.reader
        if not getattr(reader,'remote',False) or not getattr(reader,'epoch',None) or not sids:return
        with self.lock:
            # A restored commit's probe covers the ancestors it recorded; probing the session alone would differ.
            for sid in sids:self._restore_commit(sid)
        groups={sid:[sid,*((self._admitted.get(sid) or {}).get('ancestors') or [])] for sid in sids}
        wanted=sorted({member for group in groups.values() for member in group})
        if not all(re.fullmatch(r'ses_[A-Za-z0-9_-]+',sid) for sid in wanted):return
        rows={}
        try:
            with reader._remote_lock:
                for start in range(0,len(wanted),256):
                    value,_=reader._request('/api/experimental/owner/probe',{'owner_id':reader.owner_id,'session_ids':wanted[start:start+256]})
                    if value.get('schema')!='opencode-owner-probe/v1' or not isinstance(value.get('sessions'),list):return
                    reader._check(value.get('owner'))
                    for item in value['sessions']:rows[item['session_id']]=_probe_row(item)
        except Exception:return
        self._cycle_probes={sid:_probe_digest([rows[member] for member in group])
                            for sid,group in groups.items() if all(member in rows for member in group)}

    def _probe(self,sid):
        """Owner change signal over the session and its last known ancestors."""
        probe=getattr(self.reader,'probe',None)
        if not probe:return None
        known=self._admitted.get(sid)
        try:return probe([sid,*(known['ancestors'] if known else [])])
        except Exception:return None

    def _commit_still_current(self,sid,scope):
        """This epoch's CURRENT commit for the same scope, with its cursor: still a valid snapshot of memory."""
        prior=self.store.admission(sid);cursor,_=self.store.stream('owner:'+sid)
        return bool(prior and cursor and prior['state']=='CURRENT' and prior['privacy_epoch']==2
                    and prior.get('trust_epoch_id')==self.epoch['epoch_id'] and prior['scope']==scope.as_dict())

    def _unchanged(self,sid,scope,probe,*,check_age=True):
        """Unchanged owner inputs since the last CURRENT commit need no replay.

        The probe was read before that commit's snapshot, so any later owner
        write differs. The persisted admission must still be that commit. Only
        a tombstone can change this session's episodes from outside its own
        journal (supersession is written by its own sync; inherited deletion
        markers are tombstones), so a newer tombstone on it or an ancestor forces
        the full path; one on another session does not, or each deletion replays
        every session. A periodic full replay bounds a missed signal; Bridge
        always fences recall itself. scope None (remote scheduling only) leaves
        the scope comparison to sync().
        """
        known=self._admitted.get(sid)
        if (probe is None or not known or known['probe']!=probe
                or (check_age and time.monotonic()-known['at']>self.cfg['capture'].get('full_resync_seconds',30))):return False
        prior=self.store.admission(sid)
        if (not prior or prior['state']!='CURRENT' or prior['privacy_epoch']!=2 or prior['updated_at']!=known['updated_at']
                or prior.get('trust_epoch_id')!=self.epoch['epoch_id']
                or (scope is not None and prior['scope']!=scope.as_dict())):return False
        newest=self.store.newest_tombstone([sid,*known['ancestors']])
        return newest is None or newest<prior['updated_at']

    def _requirement_record(self,sid,scope,redactor,entry):
        """One transition of Core's obligation log as a REQUIREMENT_STATUS index record.

        Core decides every requirement state and records it in the owner journal; memory keeps that record with
        its journal proof so recall can say what is still open and what Core recorded as done, by whom and why. It
        never derives, changes or writes back a state (decision 2, 2026-10-19).
        """
        event=entry.get('event') or {};data=event.get('data') or {}
        if entry.get('trust_state') not in E.TRUSTED:return None,'owner_obligation_origin_unverified'
        if (entry.get('scope_observation') or {}).get('scope')!=scope.as_dict():return None,'owner_obligation_scope_changed'
        if (data.get('sessionID')!=sid or not isinstance(data.get('key'),str) or not isinstance(data.get('status'),str)
                or not re.fullmatch('[a-f0-9]{64}',str(entry.get('sha256') or ''))):
            return None,'owner_obligation_unrecognized'
        content={k:data[k] for k in ('key','kind','status','subject','actor','cause','reason','related') if data.get(k) is not None}
        raw={'event_type':'requirement_status','canonical_session_id':sid,'message_id':data.get('subject'),
             'source_record_id':f"{sid}:obligation:{entry.get('event_id')}",'content':content,
             'actor_type':'user' if data.get('actor')=='user' else 'system',
             'event_time':iso_millis(event.get('created') if type(event.get('created')) is int else entry.get('observed_at_ms')),
             'recorded_at':datetime.now(timezone.utc).isoformat(),'status':data.get('status')}
        raw['source_hash']=digest(content)
        raw['source_revision']=str(entry['revision'])+':'+raw['source_hash']
        proof={'epoch_id':self.epoch['epoch_id'],'source_hash':raw['source_hash'],'observed_at_ms':entry.get('observed_at_ms'),
               'journal_revision':entry['revision'],'owner_event_seq':entry.get('event_seq'),'event_id':entry.get('event_id'),
               'journal_head_sha256':entry['sha256'],'entry_sha256':entry['sha256'],'scope':scope.as_dict(),
               'origin_status':entry['trust_state'],'owner_event_type':'session.obligation.recorded'}
        record=normalize(raw,SourceContext('opencode_projection',scope,redactor,'owner:'+sid,
            extra={'trust_epoch_id':self.epoch['epoch_id'],'trust_status':entry['trust_state'],'owner_proof':proof}))
        if not self.store.record_trusted(record):return None,'owner_proof_not_admitted'
        return record,None

    def _manual_recall_inputs(self,raw,sid,scope):
        """Causal references from the native memory tool result, never prose.

        A reference grants no independent authority. Its typed scope/epoch
        binding prevents unrelated tool output from poisoning this session's
        deletion lineage. The original result remains immutable canonical data.
        """
        if raw.get('event_type')!='memory_recall' or raw.get('tool_name')!='engineering_memory_recall':return []
        # Core appends its operation feedback after the tool's own JSON (tool/feedback.ts, 2026-10-25): the whole
        # content never parsed again, and every manual recall since lost its lineage without a sound.
        try:frame,_=json.JSONDecoder().raw_decode(raw.get('content',''))
        except (ValueError,TypeError):return []
        if (not isinstance(frame,dict) or frame.get('type')!='ENGINEERING_MEMORY' or frame.get('version')!=1
                or frame.get('status') not in ('available','partial') or frame.get('scope')!=scope.as_dict()):return []
        bound=frame.get('binding') or {}
        if (bound.get('session_id')!=sid or bound.get('trust_epoch_id')!=self.epoch['epoch_id']
                or bound.get('admission_state')!='CURRENT' or bound.get('privacy_policy')!=self.epoch['privacy_policy']):return []
        sources=frame.get('sources')
        if not isinstance(sources,list) or len(sources)>4096:return []
        ids=[]
        for source in sources:
            if (not isinstance(source,dict) or not re.fullmatch('ev_[a-f0-9]{64}',source.get('id',''))
                    or not re.fullmatch('[a-f0-9]{64}',source.get('source_hash',''))
                    or source.get('scope')!=scope.as_dict()):return []
            ids.append(source['id'])
        return list(dict.fromkeys(ids))

    def _sync(self,sid,directory,*,allow_periodic=True):
        sync_started=time.monotonic()
        self.sync_phases={}
        self._sync_directory=(sid,directory)  # what _gap_settled checks for a session the store has no row for
        self._origins_fresh=False
        # Before the scope read, which is a snapshot too: after a restart it should find what was judged.
        self._restore_memo(sid)
        # And the commit, so an unchanged scope is re-observed from the owner's probe as before the restart (_scope).
        self._restore_commit(sid)
        try:scope=self._scope(directory,sid)
        except Exception as exc:
            if getattr(self.reader,'remote',False):
                fact=export_fact(exc)
                if fact is None:raise OwnerUnreachable(unreachable_code(exc)) from None
                if fact.startswith('remote_owner_scope_pending:'):
                    result=self._revision_pending(sid,fact.split(':',1)[1]);self._scope_observed(sid)
                    return result
                result=self._export_denied(sid,fact);self._scope_observed(sid)
                return result
            raise
        self._scope_observed(sid)
        self.__dict__.setdefault('_pending',{}).pop(sid,None)
        probe=self._probe(sid);self._sync_probe=probe
        settled=self._settled_denial(sid,scope,probe)
        if settled:return settled
        if self._unchanged(sid,scope,probe):
            return {'allowed':True,'state':'CURRENT','owner_revision':self.store.admission(sid)['owner_revision'],'inserted':0,'path':'unchanged'}
        if not allow_periodic and self._unchanged(sid,scope,probe,check_age=False):
            # Keep the old commit and replay deadline. This is a scheduler
            # deferral, not a newly observed CURRENT owner revision.
            return {'allowed':True,'state':'CURRENT','owner_revision':self.store.admission(sid)['owner_revision'],
                    'inserted':0,'path':'periodic_deferred'}
        # Pre-T0 sessions stay quarantined for the whole epoch. Decide that from
        # the owner head alone instead of replaying every legacy history each
        # cycle; an unchanged denial is not rewritten.
        legacy=getattr(self.reader,'legacy_origin',None)
        try:is_legacy=bool(legacy and legacy(sid))
        except Exception:is_legacy=False
        if is_legacy:
            reason='legacy_or_unverified_owner_origin';prior=self.store.admission(sid)
            if (prior and prior['state']=='QUARANTINED' and prior['reason']==reason and prior['privacy_epoch']==2
                    and prior.get('trust_epoch_id')==self.epoch['epoch_id'] and prior['scope']==scope.as_dict()):
                return {'state':'QUARANTINED','reason':reason,'allowed':False,'path':'legacy_quarantined'}
            return {**self._denied(sid,scope,None,'QUARANTINED',reason),'path':'legacy_quarantined'}
        from .sources.owner import SUMMARY
        cursor,_=self.store.stream('owner:'+sid)
        after=(cursor or {}).get('journal_revision',0)
        try:snapshot,consumer,memo=self._fold(sid,directory,scope,after)
        except Exception as exc:
            if getattr(self.reader,'remote',False):
                fact=export_fact(exc)
                if fact is None:raise OwnerUnreachable(unreachable_code(exc)) from None
                return self._export_denied(sid,fact)
            return self._denied(sid,scope,None,'UNAVAILABLE','owner_snapshot_unavailable')
        root=memo.get(sid) or {}
        pending=[*root.get('pending',()),*consumer.mutations]
        frame_steps=sorted([*root.get('frames',()),*consumer.frames],key=lambda step:step[0])
        self._sync_fold=(sid,snapshot,memo,consumer,set(root.get('manual',()))|consumer.manual,after,pending,frame_steps)
        capture_snapshot={**snapshot,'deleted':False}
        check=evaluate(capture_snapshot,None,scope,trusted_epoch=self.epoch)
        if check['state'] not in ('CURRENT','LAGGING'):
            # remote: fail-closed but retryable; the reason stays the explicit one (health shows WHY, 2026-10-20)
            if getattr(self.reader,'remote',False):
                code=pending_gap(snapshot) if check['reason'] in ('owner_capture_gap','owner_ancestor_capture_gap') else None
                if code:return self._revision_pending(sid,code)
                return self._scope_unavailable(sid,reason=check['reason'])
            return self._denied(sid,scope,snapshot,check['state'],check['reason'])
        if (snapshot.get('privacy_complete',snapshot.get('ancestry_privacy_complete')) is not True
                or not isinstance(snapshot.get('privacy_inputs'),list)):
            reason=projection_reason(snapshot) or 'owner_privacy_history_or_ancestry_gap'
            if getattr(self.reader,'remote',False):return self._scope_unavailable(sid,reason=reason)
            return self._denied(sid,scope,snapshot,'GAP',reason)
        redactor=self.redactor.scoped();private=False
        # Journal privacy: what committed syncs folded, then this sync's new entries.
        for known in memo.values():
            redactor.include(known['secrets']);private=private or known['private']
        for owner,secrets in consumer.secrets.items():
            redactor.include(secrets);private=private or consumer.private[owner]
        for element,depth in _privacy_elements(snapshot['privacy_inputs']):
            secrets,flag=self._privacy_of(element,depth)
            redactor.include(secrets);private=private or flag
        prior=self.store.admission(sid)
        if private or (prior and prior['reason']=='private_conversation_lineage'):
            with self.store.tx() as db:
                self.store.add_tombstone(db,'session:'+sid,None,'private_conversation_lineage')
                self._withdraw(db,sid,scope,'private_conversation_lineage')
                self.store.set_admission(db,sid,scope.as_dict(),revision(snapshot),2,'QUARANTINED',
                    'private_conversation_lineage',{'POLICY_EXCLUDED':len(pending)},
                    trust_epoch_id=self.epoch['epoch_id'])
            self._sync_fold=None;self._forget_checkpoint(sid)
            return {'allowed':False,'state':'QUARANTINED','reason':'private_conversation_lineage'}
        if snapshot.get('deleted'):
            try:fresh=self.reader.snapshot(sid,SUMMARY)
            except Exception as exc:
                if getattr(self.reader,'remote',False):
                    fact=export_fact(exc)
                    if fact is None:raise OwnerUnreachable(unreachable_code(exc)) from None
                    return self._export_denied(sid,fact)
                raise
            if (getattr(self.reader,'remote',False) and (fresh.get('privacy_complete') is not True
                    or evaluate({**fresh,'deleted':False},None,scope,trusted_epoch=self.epoch)['state'] not in ('CURRENT','LAGGING'))):
                return self._scope_unavailable(sid)
            if revision(fresh)!=revision(snapshot):return self._denied(sid,scope,fresh,'LAGGING','owner_changed_during_capture')
            with self.store.tx() as db:
                self.store.add_tombstone(db,'session:'+sid,None,'owner_session_deleted')
                self._withdraw(db,sid,scope,'owner_session_deleted')
                db.execute('UPDATE sessions SET deleted_at=? WHERE session_id=?',(time.time(),sid))
                self.store.set_stream(db,'owner:'+sid,snapshot['watermark'],{'epoch_id':self.epoch['epoch_id']},'owner_journal')
                self.store.set_admission(db,sid,scope.as_dict(),revision(snapshot),2,'QUARANTINED',
                    'owner_session_deleted',{'TOMBSTONED':1},trust_epoch_id=self.epoch['epoch_id'])
            self._sync_fold=None;self._forget_checkpoint(sid)
            return {'allowed':False,'state':'QUARANTINED','reason':'owner_session_deleted'}
        native=snapshot.get('session') or snapshot.get('last_session') or {}
        info={'id':sid,'projectID':native.get('project_id'),'location':{'directory':directory},
              'parentID':native.get('parent_id'),'title':native.get('title',''),
              'time':{'created':native.get('time_created'),'updated':native.get('time_updated')},
              'capture_privacy':{'checked':True,'private':False,'policy':redactor.policy_version,
                  'coverage':'post_t0_owner_journal_and_verified_ancestors','epoch_id':self.epoch['epoch_id']}}
        records=[];invalidations=[];gaps=[];latest={};newest_ms=None;touched=[]
        phase_started=time.monotonic()
        self.sync_phases['owner_ms']=round((phase_started-sync_started)*1000,1)
        manual_inputs=set(root.get('manual',()))|consumer.manual
        framed,frame_at=set(),0
        known_sources=self.__dict__.setdefault('_frame_sources',{})
        if len(known_sources)>PRIVACY_MEMO_LIMIT:known_sources.clear()
        for mutation in pending:
            proof=copy.deepcopy(mutation.get('owner_proof') or {})
            while frame_at<len(frame_steps) and frame_steps[frame_at][0]<=proof.get('journal_revision',0):
                framed|=resolve_frame_sources(self.store,frame_steps[frame_at][1],known_sources)
                frame_at+=1
            if proof.get('journal_revision',0)<=after:
                # Replay the historical native tool results in journal order so
                # later calls never alter the lineage of an earlier revision.
                if mutation.get('op')=='upsert' and mutation.get('row') and mutation.get('trust_status') in E.TRUSTED:
                    from .sources.owner import projected_message
                    older,_=expand_message(projected_message(mutation['row']),info,recorded_at=datetime.now(timezone.utc).isoformat(),
                        archive_host=archive_host_for(scope),media_archive=self.media_archive)
                    for raw in older:manual_inputs.update(self._manual_recall_inputs(raw,sid,scope))
                continue
            if mutation.get('trust_status') not in E.TRUSTED:
                gaps.append('owner_mutation_origin_unverified');continue
            if type(proof.get('observed_at_ms')) is int:newest_ms=max(newest_ms or 0,proof['observed_at_ms'])
            if proof.get('scope')!=scope.as_dict():gaps.append('owner_mutation_scope_changed');continue
            row=mutation.get('row')
            if row is None and mutation.get('row_json'):row=json.loads(mutation['row_json'])
            mid=mutation.get('message_id') or (row or {}).get('id')
            if mutation.get('op')=='delete':
                old=[*self._message_records(sid,mid),*[r for r in records if r.get('message_id')==mid]]
                raw=tombstone_record(sid,reason='owner_message_deleted',targets=[r['evidence_id'] for r in old],
                    recorded_at=datetime.now(timezone.utc).isoformat(),event_time=iso_millis(proof.get('observed_at_ms')))
                raw['source_record_id']=str(mid)+':deleted:'+str(proof['journal_revision'])
                raws=[raw]
            elif mutation.get('op')=='upsert' and row:
                from .sources.owner import projected_message
                raws,found=expand_message(projected_message(row),info,recorded_at=datetime.now(timezone.utc).isoformat(),
                    archive_host=archive_host_for(scope),media_archive=self.media_archive,identify=self._identifier())
                gaps.extend(g['code'] for g in found)
            else:gaps.append('owner_mutation_unrecognized');continue
            for raw in raws:
                manual_inputs.update(self._manual_recall_inputs(raw,sid,scope))
                raw['source_hash']=proof.get('source_hash')
                # What capture states of the file items (media_identity) is beside the record, never part of its revision.
                raw['source_revision']=str(proof['journal_revision'])+':'+digest({k:v for k,v in raw.items() if k not in ('recorded_at','media_identity')})
                refs=mutation.get('derived_from') or []
                raw['derived_from_refs']=copy.deepcopy(refs)
                raw['derived_from']=list(dict.fromkeys([*raw.get('derived_from',[]),
                    *[owner_reference(self.epoch['epoch_id'],ref) for ref in refs]]))
                # As Core records memory on these rows only: a user's own statement is not derived from a frame.
                row_framed=framed if (row or {}).get('type') in ('assistant','compaction','context-compressed') else set()
                memory_ids=sorted(set(mutation.get('memory_source_ids') or [])|manual_inputs|row_framed)
                if memory_ids:
                    raw['lineage']={**raw.get('lineage',{}),'runtime_inputs':memory_ids,
                                    'runtime_frame_refs':mutation.get('runtime_frame_refs') or []}
                    if raw['event_type'] in ('assistant_message','native_summary','acp_summary','memory_recall','synthetic_context'):
                        raw.update(memory_origin=True,synthetic=True)
                        raw['derived_from']=list(dict.fromkeys([*raw['derived_from'],*memory_ids]))
                if (mutation.get('origin') or {}).get('kind') in ('fork','fork_copy','import','external_import','memory_derived'):
                    raw.update(synthetic=True,memory_origin=True,lineage_status='owner_derived')
                # A validator's stdout cannot attest its own executable. Only
                # the owner's native terminal event can carry this observation.
                identity=((row or {}).get('data') or {}).get('metadata',{}).get('owner_execution_identity')
                binding=(self.epoch.get('owner') or {}).get('operator_binding_sha256')
                if (isinstance(identity,dict) and raw['event_type']=='tool_result' and (row or {}).get('type')=='shell'
                        and proof.get('owner_event_type')=='session.shell.ended'
                        and (mutation.get('origin') or {}).get('kind')=='native_revision'
                        and identity.get('observer')=='native_owner' and identity.get('verified') is True
                        and binding and identity.get('operator_binding_sha256')==binding
                        and isinstance(identity.get('validator_sha256'),str)
                        and re.fullmatch('[a-f0-9]{64}',identity['validator_sha256'])
                        and identity.get('command_sha256')==hashlib.sha256((raw.get('tool_arguments') or {}).get('command','').encode()).hexdigest()
                        and identity.get('validator_sha256_before')==identity.get('validator_sha256')
                        and identity.get('validator_sha256_after')==identity.get('validator_sha256')):
                    raw['execution_identity']=identity
                # After source_revision is fixed, so what is stated of it never makes a new revision of a record.
                origin=self._code_origin(sid,mid,raw,row,native)
                record=normalize(raw,SourceContext('opencode_projection',scope,redactor,'owner:'+sid,
                    extra={'trust_epoch_id':self.epoch['epoch_id'],'trust_status':mutation['trust_status'],'owner_proof':proof,
                           **({'code_origin':origin} if origin else {})}))
                if not self.store.record_trusted(record):gaps.append('owner_proof_not_admitted');continue
                records.append(record)
                old=[*self.store.by_source('opencode_projection',raw['source_record_id']),
                     *([latest[raw['source_record_id']]] if raw['source_record_id'] in latest else [])]
                invalidations.extend((r['evidence_id'],record['evidence_id'],proof['observed_at_ms']) for r in old
                    if r['evidence_id']!=record['evidence_id'] and r['canonical_session_id']==sid)
                touched.extend(r for r in old if r['evidence_id']!=record['evidence_id'])
                latest[raw['source_record_id']]=record
        for entry in getattr(consumer,'obligations',()):
            record,why=self._requirement_record(sid,scope,redactor,entry)
            if why=='owner_obligation_unrecognized':
                # The index is auxiliary: an entry shape it does not know is skipped and counted, never a session GAP.
                self.__dict__['requirement_entries_skipped']=self.__dict__.get('requirement_entries_skipped',0)+1;continue
            if why:gaps.append(why);continue
            if record['source_record_id'] in {r['source_record_id'] for r in records}:continue
            records.append(record)
        if gaps:return self._denied(sid,scope,snapshot,'GAP',sorted(set(gaps))[0])
        self.sync_phases['normalize_ms']=round((time.monotonic()-phase_started)*1000,1)
        phase_started=time.monotonic()
        # Privacy/source changes during normalization cannot publish CURRENT.
        try:fresh=self.reader.snapshot(sid,SUMMARY)
        except Exception as exc:
            if getattr(self.reader,'remote',False):
                fact=export_fact(exc)
                if fact is None:raise OwnerUnreachable(unreachable_code(exc)) from None
                return self._export_denied(sid,fact)
            raise
        # Scope checks can become false without changing journal revision (for
        # example a remote HEAD edit). An equal watermark cannot conceal gaps.
        if (getattr(self.reader,'remote',False) and (fresh.get('privacy_complete') is not True
                or evaluate(fresh,None,scope,trusted_epoch=self.epoch)['state'] not in ('CURRENT','LAGGING'))):
            return self._scope_unavailable(sid)
        if revision(fresh)!=revision(snapshot):
            if self._commit_still_current(sid,scope):
                # The owner moved while this sync normalized, which proves nothing against the snapshot committed
                # earlier: its cursor and CURRENT admission still say exactly what memory holds. Demoting it to LAGGING
                # (the old path) denied the turn-start snapshot, which needs a CURRENT commit, for the most active
                # sessions: 55 of 554 automatic recalls on 2026-10-20. The next sync captures the new revision.
                return {'allowed':False,'state':'LAGGING','reason':'owner_changed_during_capture','path':'raced'}
            return self._denied(sid,scope,fresh,'LAGGING','owner_changed_during_capture')
        self.sync_phases['owner_ms']+=round((time.monotonic()-phase_started)*1000,1)
        phase_started=time.monotonic()
        touched.extend(records)
        with self.store.tx() as db:
            result=self.store.put_records(db,'owner:'+sid,records,snapshot['watermark'])
            for previous,current,observed in invalidations:self.store.supersede(db,previous,current,observed)
            self.store.upsert_session(db,sid,scope_key_=scope_key(scope),directory=directory,
                info=redactor.value(info),captured_updated=native.get('time_updated'),backfill_done=True)
            self._episodes(db,sid,scope,redactor.value(info),touched)
            # The probe read before this commit's snapshot, as _unchanged() compares it: the bridge fences a source
            # session against it (bridge._unchanged_sources) instead of re-reading that session's whole snapshot.
            self.store.set_stream(db,'owner:'+sid,snapshot['watermark'],{'epoch_id':self.epoch['epoch_id'],
                'owner_probe':probe,'ancestors':[a['session_id'] for a in snapshot.get('ancestors') or [] if a.get('session_id')]},
                'owner_journal')
            self.store.set_admission(db,sid,scope.as_dict(),revision(snapshot),2,'CURRENT','exact_owner_epoch_admitted',
                {'RAW_SEEN':len(consumer.mutations),'NORMALIZED':result['inserted']},
                trust_epoch_id=self.epoch['epoch_id'])
            for row in db.execute("SELECT gap_id FROM gaps WHERE stream_id=? AND state='open'",('owner:'+sid,)).fetchall():
                self.store.resolve_gap(db,row[0],{'reason':'exact_owner_revision_requalified',
                    'epoch_id':self.epoch['epoch_id'],'owner_revision':revision(snapshot)})
        self._admitted[sid]={'probe':probe,'at':time.monotonic(),'updated_at':self.store.admission(sid)['updated_at'],
                             'ancestors':[a['session_id'] for a in snapshot.get('ancestors') or [] if a.get('session_id')]}
        self._remember_fold(sid,snapshot,memo,consumer,manual_inputs,after,[],frame_steps,committed=True)
        self.sync_phases['commit_ms']=round((time.monotonic()-phase_started)*1000,1)
        return {'allowed':True,'state':'CURRENT','owner_revision':revision(snapshot),'inserted':result['inserted'],'path':'replayed',
                'lag_ms':None if newest_ms is None else max(0,round(time.time()*1000)-newest_ms)}

    def _identifier(self):
        """One media_identity.Identifier per process: its caches are what keep a file from being hashed again each cycle."""
        if self.cfg['capture'].get('media_identity',True) is not True:return None
        found=self.__dict__.get('_media_identity')
        if found is None or found._archive_arg is not self.media_archive:
            from .media_identity import Identifier
            found=self._media_identity=Identifier(self.media_archive)
        return found

    def _code_origin(self,sid,mid,raw,row,native):
        """What Core's own records state of this record (sources.execution). A source that cannot be read states nothing, and the capture goes on."""
        if not row or raw.get('event_type')=='tombstone':
            return None
        try:
            origins=self.__dict__.get('_origins')
            if origins is None:
                origins=self._origins=CodeOrigins.beside(self.cfg['opencode']['db'])
            if not self.__dict__.get('_origins_fresh'):
                origins.refresh();self._origins_fresh=True
            identity=raw.get('execution_identity') if isinstance(raw.get('execution_identity'),dict) else {}
            return stated_origin(origins,session_id=sid,message_id=mid,call_id=raw.get('tool_call_id'),
                parent_call_id=identity.get('parent_call_id'),row_data=row.get('data'),session=native)
        except Exception:
            self.__dict__['code_origin_failures']=self.__dict__.get('code_origin_failures',0)+1
            return None

    def _fold(self,sid,directory,scope,after):
        """A snapshot that delivers only the journal material committed syncs have not folded.

        A memo is used only while the owner journal still continues from its head
        sha; otherwise that session is replayed from its first entry.
        """
        self._restore_memo(sid)
        known=self._admitted.get(sid)
        memo={owner:self._fold_memo[owner] for owner in [sid,*(known['ancestors'] if known else [])] if owner in self._fold_memo}
        # A memo kept across a restart may lag the committed cursor: what it has not seen comes as history.
        if sid in memo and (not memo[sid]['root'] or (memo[sid]['after']!=after and not (memo[sid].get('restored') and memo[sid]['after']<=after))):
            memo.pop(sid)
        for _ in range(2):
            consumer=_SyncConsumer(self,sid,{owner:value['revision'] for owner,value in memo.items()},after,
                                   {'id':sid,'location':{'directory':directory}},scope)
            snapshot=self.reader.snapshot(sid,consumer)
            heads={sid:snapshot['watermark'],**{a['session_id']:a['watermark'] for a in snapshot.get('ancestors') or []}}
            memo={owner:value for owner,value in memo.items() if owner in heads}
            broken=[owner for owner,value in memo.items()
                    if consumer.first.get(owner,heads[owner].get('journal_head_sha256'))!=value['sha']]
            if not broken:return snapshot,consumer,memo
            for owner in broken:
                memo.pop(owner);self._fold_memo.pop(owner,None)
        raise ValueError('owner_journal_fold_memo_inconsistent')

    def _remember_fold(self,sid,snapshot,memo,consumer,manual,after,pending,frames,*,committed):
        """Fold memo per session in this snapshot. For the captured session, ``manual`` is the
        manual recall inputs of its mutations up to ``after`` (its committed cursor), ``pending`` its
        verified mutations after it, which a committed sync normalized, and ``frames`` its runtime frames'
        (revision, source ids) so far, which a later sync's new messages have also seen."""
        heads={sid:snapshot['watermark'],**{a['session_id']:a['watermark'] for a in snapshot.get('ancestors') or []}}
        for owner,watermark in heads.items():
            prior=memo.get(owner) or {}
            self._fold_memo.pop(owner,None)
            if not isinstance(watermark.get('journal_revision'),int):continue
            if owner==sid and sum(m.get('row_json_bytes') or len(m.get('row_json') or '') for m in pending)>PENDING_FOLD_BYTES:continue
            while len(self._fold_memo)>=4096:self._fold_memo.pop(next(iter(self._fold_memo)))
            self._fold_memo[owner]={'revision':watermark['journal_revision'],'sha':watermark['journal_head_sha256'],
                'secrets':frozenset(prior.get('secrets',()))|frozenset(consumer.secrets.get(owner,())),
                'private':prior.get('private',False) or consumer.private.get(owner,False),
                'root':owner==sid,'manual':frozenset(manual) if owner==sid else frozenset(),
                'frames':tuple(frames) if owner==sid else (),
                'after':(watermark['journal_revision'] if committed else after) if owner==sid else None,
                'pending':[] if committed or owner!=sid else list(pending)}
        store=self._checkpoints()
        if store is not None and committed:
            store.save_memo(sid,{**{owner:self._fold_memo[owner] for owner in heads if owner in self._fold_memo},
                                 'rows':self.reader.row_memos_of(list(heads))},memo_code())

    def _message_records(self,sid,mid):
        return self.store.session_message_records(sid,mid)

    def _withdraw(self,db,sid,scope,reason):
        for row in db.execute('SELECT episode_id FROM episodes WHERE session_id=?',(sid,)).fetchall():
            db.execute("UPDATE episodes SET status='deleted',updated_at=? WHERE episode_id=?",(time.time(),row[0]))
            for lane,doc in [('episodes',row[0]),('claims',row[0]+':claim')]:
                self.store.enqueue(db,lane,'delete',doc,{'document_id':doc,'scope':scope.as_dict(),'reason':reason,
                    'trust_epoch_id':self.epoch['epoch_id']})

    def _compose_from(self,db,sid,scope,info,touched):
        """Which of the session's turns this commit needs composed: None for all of them, False for none, else the
        (event time, record id) of the idle marker they follow. A turn composes the same until a record of it changes or
        an idle marker closes it. What a commit cannot show takes the whole session: a new title or label (every turn's
        text names them), a tombstone, an episode withdrawn meanwhile, the first commit of this process and, for evidence
        that arrived outside a commit, once every FULL_COMPOSE_S."""
        known=self.__dict__.setdefault('_full_compose',{}).get(sid)
        names=(info.get('title'),scope.project_label)
        if (known is None or known[0]!=names or time.time()-known[1]>=FULL_COMPOSE_S
                or any(r.get('tombstones') or not r.get('event_time') for r in touched)
                or db.execute("SELECT 1 FROM episodes WHERE session_id=? AND status='deleted' AND updated_at>=? LIMIT 1",(sid,known[1])).fetchone()):
            return None
        if not touched:return False
        earliest=min(r['event_time'] for r in touched)
        last=self.store.last_idle_marker(db,sid)
        if last is None:return False
        if last[0] is None:return None
        if earliest>last[0]:return False
        return self.store.last_idle_marker(db,sid,before=earliest) or None

    def _composed(self,sid,scope,info,after=None):
        """This epoch's episode of every closed turn in the session's live records, or of those after an idle marker."""
        for turn in closed_turns(self._live_records(sid,after)):
            ep=compose(info,scope.project_label,turn)
            ep['episode_id']='ep_'+digest([self.epoch['epoch_id'],sid,turn['closing']['source_record_id']])[:32]
            ep['trust_epoch_id']=self.epoch['epoch_id'];ep['doc']['trust_epoch_id']=self.epoch['epoch_id']
            yield ep

    def _live_records(self,sid,after):
        """The session's live records in turn order, after an idle marker if given, one at a time."""
        now=time.time()
        records=self.store.session_records_in_order(sid,since=after[0] if after else None)
        batch=[]
        def settled(rows):
            dead=self.store.tombstoned([r['evidence_id'] for r in rows])
            return [r for r in rows if r['evidence_id'] not in dead and r['evidence_class']!='TOMBSTONE' and self.store.live_at(r['evidence_id'],now)]
        for record in records:
            if after and ((record.get('event_time') or ''),record['source_record_id'])<=after:continue
            batch.append(record)
            if len(batch)>=64:
                yield from settled(batch)
                batch=[]
        if batch:yield from settled(batch)

    def _commit_episode(self,db,sid,scope,ep):
        """True when this episode now has a retain on its way."""
        if not self.store.upsert_episode(db,ep) or not ep['deliverable']:return False
        metadata={'episode_id':ep['episode_id'],'session_id':sid,'revision':ep['revision'],
            'scope':scope.as_dict(),'outcome':ep['outcome'],'trust_epoch_id':self.epoch['epoch_id']}
        self.store.enqueue(db,'episodes','retain',ep['episode_id'],{'text':ep['doc']['text'],
            'timestamp':ep['event_time'],'metadata':metadata,'member_ids':ep['member_ids']})
        return True

    def _episodes(self,db,sid,scope,info,touched=()):
        after=self._compose_from(db,sid,scope,info,touched)
        if after is False:return
        for ep in self._composed(sid,scope,info,after):self._commit_episode(db,sid,scope,ep)
        if after is None:
            known=self.__dict__.setdefault('_full_compose',{})
            while len(known)>=4096:known.pop(next(iter(known)))
            known.pop(sid,None)
            known[sid]=((info.get('title'),scope.project_label),time.time())


def _probe_row(item):
    """One session's probe row exactly as RemoteOwnerReader.probe builds it (that file is pinned by qualification)."""
    return [item["session_id"],
            [item["head"]] if item.get("head") is not None else None,
            [item["event_seq"]] if item.get("event_seq") is not None else None,
            [item["frames"]] if item.get("frames") is not None else None,
            list(item["session"].values()) if item.get("session") else None,
            [item["messages"]["count"], item["messages"]["max_seq"], item["messages"]["max_time_updated"], item["messages"]["sum_bytes"]]]


def _probe_digest(rows):
    from .sources.owner import digest_bytes
    return digest_bytes(json.dumps(rows, default=lambda v: v.hex() if isinstance(v, bytes) else str(v)).encode())


def owner_admission(reader,store,sid,scope,receipt):
    from .sources.owner import SUMMARY
    try:return evaluate(reader.snapshot(sid,SUMMARY),store.admission(sid),scope,trusted_epoch=receipt)
    except Exception:return {'allowed':False,'state':'UNAVAILABLE','reason':'owner_admission_unavailable'}
