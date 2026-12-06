"""Freeze one trusted closed-episode packet shared by all DRAFT extractors.

This navigation packet adds zero independent corroboration. It excludes derived
records from procedural support and never supplies an ACTIVE/holdout assertion.
"""
from ..canonical import validate as validate_canonical
from ..epoch import validate as validate_epoch
from ..privacy import POLICY_VERSION
from ..scope import FIELDS
from ..store import digest,jdump
from .ledger import GateError,exact_scope,private_clean


def freeze(canonical,episode_ids,*,required_mode='QUALIFICATION'):
    epoch=validate_epoch(canonical.trusted_epoch())
    if epoch['mode']!=required_mode:raise GateError('extractor_packet_epoch_mode_mismatch')
    if not episode_ids or len(episode_ids)!=len(set(episode_ids)):raise GateError('distinct_closed_episode_ids_required')
    scope=None;episodes=[];supports={}
    for episode_id in episode_ids:
        ep=canonical.episode(episode_id)
        if not ep or ep.get('trust_epoch_id')!=epoch['epoch_id'] or ep.get('status')!='current' or not ep.get('closing_ref'):
            raise GateError('legacy_open_or_deleted_episode_cannot_be_frozen')
        ids=list(dict.fromkeys([*ep['member_ids'],ep['closing_ref']]))
        if canonical.tombstoned([*ids,'session:'+ep['session_id']]):raise GateError('tombstoned_episode_cannot_be_frozen')
        records=[]
        for eid in ids:
            record=canonical.get(eid)
            if not record or record['canonical_session_id']!=ep['session_id'] or canonical.record_trusted(record) is not True or record.get('trust_epoch_id')!=epoch['epoch_id']:
                raise GateError('source_record_epoch_or_session_mismatch')
            validate_canonical(record)
            if record.get('privacy',{}).get('policy')!=POLICY_VERSION or record.get('privacy',{}).get('excluded'):
                raise GateError('source_record_privacy_policy_mismatch')
            fresh_scope=exact_scope(record)
            if callable(getattr(canonical,'admission',None)):
                captured=canonical.admission(record['canonical_session_id'])
                if (not captured or captured.get('state')!='CURRENT' or captured.get('privacy_epoch')!=2
                        or captured.get('scope')!=fresh_scope or captured.get('trust_epoch_id')!=epoch['epoch_id']):
                    raise GateError('packet_source_session_not_CURRENT')
            if scope is None:scope=fresh_scope
            elif scope!=fresh_scope:raise GateError('frozen_packet_cross_scope')
            independent=(record.get('independent') is True and record.get('evidence_class') not in
                         ('MODEL_CLAIM','DERIVED_SUMMARY','MEMORY_RECALL','STATE_PROJECTION','TOOL_REQUEST','DERIVED_CONTEXT')
                         and not (record.get('synthetic') or record.get('memory_origin') or record.get('derived_from') or record.get('fork_copy_of')))
            ref={k:record.get(k) for k in ('evidence_id','source_hash','content_hash','evidence_class','authority_level','completion_state','exit_code','event_time','tool_name','tool_arguments','content')}
            ref['eligible_procedural_support']=independent
            records.append(ref)
            if independent:supports[eid]=record['source_hash']
        closing=canonical.get(ep['closing_ref'])
        if closing.get('evidence_class')!='STATE_PROJECTION' or closing.get('event_type')!='projected_transition' or not isinstance(closing.get('content'),dict) or closing['content'].get('type')!='idle':
            raise GateError('owner_closed_transition_required')
        episodes.append({'episode_id':episode_id,'session_id':ep['session_id'],'revision':ep['revision'],
                         'trust_epoch_id':epoch['epoch_id'],'outcome':ep['outcome'],'closed':True,'records':records})
    if not supports:raise GateError('packet_has_no_independent_support')
    packet={'schema':'closed-engineering-bakeoff/2','trust_epoch_id':epoch['epoch_id'],
            'epoch_receipt_sha256':epoch['receipt_sha256'],'scope':scope,
            'derivation':'navigation_only_no_new_independent_evidence','episodes':episodes,
            'eligible_source_hashes':supports,'holdout':'WITHHELD; independent execution after proposal freeze'}
    private_clean(packet)
    if len(jdump(packet).encode())>192000:raise GateError('frozen_packet_byte_bound_exceeded')
    return packet


def validate_proposal(proposal,packet,extractor):
    from .ledger import validate_document
    forbidden={'status','validated','validation_receipts','execution_authority','registry_binding'}
    if not isinstance(proposal,dict) or forbidden.intersection(proposal):raise GateError('model_assigned_lifecycle_or_execution_authority')
    if proposal.get('trust_epoch_id') not in (None,packet['trust_epoch_id']):raise GateError('model_assigned_foreign_epoch')
    sop={**proposal,'skill_id':'sop_'+extractor+'_'+digest(packet)[:32], 'version':1,
         'trust_epoch_id':packet['trust_epoch_id'],'scope':packet['scope'],'extractor':extractor}
    validate_document(sop)
    if set(sop['source_episode_ids'])!={e['episode_id'] for e in packet['episodes']}:
        raise GateError('every_frozen_training_episode_must_be_cited')
    known=packet['eligible_source_hashes']
    if any(known.get(eid)!=sha for eid,sha in sop['source_hashes'].items()):
        raise GateError('invented_derived_or_changed_canonical_support')
    return sop
