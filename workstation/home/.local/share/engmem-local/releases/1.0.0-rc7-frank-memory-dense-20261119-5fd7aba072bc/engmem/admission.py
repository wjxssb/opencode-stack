"""Exact owner-watermark admission; an empty context remains the safe fallback."""
from .scope import FIELDS
from .store import digest


def revision(snapshot):
    return digest({'watermark':snapshot['watermark'], 'scope':snapshot['scope_observation'],
                   'ancestors':snapshot.get('ancestors') or [], 'epoch':snapshot.get('epoch')})


def evaluate(snapshot, captured, scope, privacy_epoch=2, *, trusted_epoch=None):
    """Return metadata only. The caller must fence this again after retrieval."""
    wanted = scope.as_dict() if hasattr(scope, 'as_dict') else scope
    def denied(state, reason):return {'allowed':False,'state':state,'reason':reason,'privacy_epoch':privacy_epoch}
    if privacy_epoch != 2:return denied('QUARANTINED','privacy_epoch_unqualified')
    if not isinstance(snapshot,dict) or snapshot.get('consistent') is not True:
        return denied('UNAVAILABLE','owner_snapshot_unavailable')
    if snapshot.get('deleted'):return denied('QUARANTINED','owner_session_deleted')
    if trusted_epoch:
        from .epoch import validate
        try:validate(trusted_epoch)
        except ValueError:return denied('QUARANTINED','trusted_epoch_invalid')
        observed_epoch=snapshot.get('epoch') or {}
        if any(observed_epoch.get(k)!=trusted_epoch.get(k) for k in ('epoch_id','t0_unix_ms','receipt_sha256')):
            return denied('QUARANTINED','owner_trusted_epoch_mismatch')
        if snapshot.get('trust_state') not in ('POST_T0','TRUSTED_POST_T0'):
            return denied('QUARANTINED','legacy_or_unverified_owner_origin')
    if snapshot.get('gaps'):return denied('GAP','owner_capture_gap')
    if any(ancestor.get('gaps') for ancestor in snapshot.get('ancestors') or []):
        return denied('GAP','owner_ancestor_capture_gap')
    observations=[snapshot.get('scope_observation') or {},
                  *[(a.get('scope_observation') or {}) for a in snapshot.get('ancestors') or []]]
    for observed in observations:
        actual=observed.get('scope') or {}
        if observed.get('status')!='ATTESTED' or any(field not in actual or actual[field]!=wanted.get(field) for field in FIELDS):
            return denied('GAP','owner_scope_or_ancestry_unproven')
    watermark=snapshot.get('watermark') or {}
    if (not isinstance(watermark.get('journal_revision'),int) or watermark['journal_revision']<=0
            or not all(watermark.get(k) for k in ('journal_head_sha256','projection_sha256','frames_sha256'))):
        return denied('GAP','owner_revision_unproven')
    if not captured:return denied('LAGGING','owner_revision_not_captured')
    if trusted_epoch and captured.get('trust_epoch_id')!=trusted_epoch['epoch_id']:
        return denied('QUARANTINED','captured_trusted_epoch_mismatch')
    if captured.get('privacy_epoch')!=privacy_epoch:return denied('QUARANTINED','captured_privacy_epoch_mismatch')
    if captured.get('state')!='CURRENT':return denied(captured.get('state','UNAVAILABLE'),captured.get('reason','capture_unavailable'))
    if captured.get('scope')!=wanted:return denied('QUARANTINED','captured_scope_mismatch')
    current=revision(snapshot)
    if captured.get('owner_revision')!=current:return denied('LAGGING','owner_revision_not_captured')
    return {'allowed':True,'state':'CURRENT','reason':'exact_owner_revision_admitted',
            'privacy_epoch':privacy_epoch,'owner_revision':current,'scope':wanted}
