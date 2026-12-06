"""Immutable trust boundary. Qualification epochs cannot masquerade as production."""
from __future__ import annotations
import json
import re
from pathlib import Path
from .store import digest

TRUSTED = {'TRUSTED_POST_T0', 'VALIDATED_PROMOTION'}
LEGACY = {'LEGACY_UNVERIFIED', 'LEGACY_QUARANTINED'}
FIELDS = ('epoch_schema', 't0_unix_ms', 'mode', 'owner', 'memory_release',
          'privacy_policy', 'schema_version', 'capture_cursor_start', 'scope_policy',
          'hindsight_namespace', 'sop_generation', 'code_provider_generation')


def create(*, t0_unix_ms, mode, owner, memory_release, privacy_policy,
           schema_version, capture_cursor_start, scope_policy, hindsight_namespace, sop_generation,
           code_provider_generation):
    payload = dict(epoch_schema='engineering-memory-epoch/2', t0_unix_ms=t0_unix_ms,
                   mode=mode, owner=owner, memory_release=memory_release,
                   privacy_policy=privacy_policy, schema_version=schema_version,
                   capture_cursor_start=capture_cursor_start, scope_policy=scope_policy,
                   hindsight_namespace=hindsight_namespace, sop_generation=sop_generation,
                   code_provider_generation=code_provider_generation)
    checksum = digest(payload)
    return validate({**payload, 'epoch_id':'memepoch_'+checksum, 'receipt_sha256':checksum})


def validate(receipt):
    if not isinstance(receipt,dict) or set(receipt) != set(FIELDS) | {'epoch_id','receipt_sha256'}:
        raise ValueError('epoch_receipt_shape')
    if receipt['epoch_schema'] != 'engineering-memory-epoch/2' or receipt['mode'] not in ('QUALIFICATION','PRODUCTION'):
        raise ValueError('epoch_receipt_mode')
    if type(receipt['t0_unix_ms']) is not int or receipt['t0_unix_ms'] <= 0:
        raise ValueError('epoch_t0_invalid')
    if not all(receipt[k] for k in FIELDS):
        raise ValueError('epoch_receipt_binding_missing')
    for field in ('owner','memory_release','capture_cursor_start','scope_policy'):
        if not isinstance(receipt[field],dict):raise ValueError('epoch_receipt_binding_shape')
    checksum = digest({field:receipt[field] for field in FIELDS})
    if receipt['receipt_sha256'] != checksum or receipt['epoch_id'] != 'memepoch_'+checksum:
        raise ValueError('epoch_receipt_hash_mismatch')
    return receipt


def load(path, *, mode=None):
    p=Path(path)
    if p.is_symlink() or not p.is_file():raise ValueError('epoch_receipt_path')
    receipt=validate(json.loads(p.read_text()))
    if mode is not None and receipt['mode']!=mode:raise ValueError('epoch_mode_mismatch')
    return receipt


def record_trusted(record, receipt):
    """Metadata predicate after the owner chain was verified by capture."""
    try:
        validate(receipt)
        if record.get('trust_epoch_id')!=receipt['epoch_id'] or record.get('trust_status') not in TRUSTED:
            return False
        proof=record.get('owner_proof') or {}
        if proof.get('epoch_id')!=receipt['epoch_id'] or proof.get('source_hash')!=record.get('source_hash'):
            return False
        if type(proof.get('observed_at_ms')) is not int or proof['observed_at_ms']<receipt['t0_unix_ms']:
            return False
        if type(proof.get('journal_revision')) is not int or proof['journal_revision']<1:
            return False
        if type(proof.get('owner_event_seq')) is not int or proof['owner_event_seq']<0 or not proof.get('event_id'):
            return False
        if any(not isinstance(proof.get(k),str) or not re.fullmatch('[a-f0-9]{64}',proof[k])
               for k in ('journal_head_sha256','entry_sha256')):
            return False
        from .scope import FIELDS as SCOPE_FIELDS
        if proof.get('scope')!={k:record.get(k) for k in SCOPE_FIELDS}:return False
        if proof.get('origin_status')!=record['trust_status']:return False
        if record['trust_status']=='VALIDATED_PROMOTION':
            promotion=record.get('promotion') or {}
            if any(not promotion.get(k) for k in ('legacy_source','validation_method','validator',
                 'validation_time','validation_evidence_id','new_trusted_evidence_id')):return False
            if promotion['new_trusted_evidence_id']!=record['evidence_id']:return False
        return True
    except (ValueError,KeyError,TypeError):
        return False
