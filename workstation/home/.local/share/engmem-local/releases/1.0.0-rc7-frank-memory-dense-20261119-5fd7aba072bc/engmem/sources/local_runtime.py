"""Active local observer fence. Historic journal bytes never arm a live owner."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading

from .owner import OwnerExportError
from .remote_owner import private_json

KEYS=frozenset({'OPENCODE_OWNER_EVIDENCE','OPENCODE_OWNER_EVIDENCE_EPOCH',
    'OPENCODE_OWNER_EVIDENCE_BINDINGS','OPENCODE_OWNER_EVIDENCE_VALIDATORS'})
OWNER_FIELDS=('pid','start_ticks','exe_sha256','native_database','native_database_device',
    'native_database_inode','service_generation')


def owner_fields(value):return {key:value.get(key) for key in OWNER_FIELDS}


class LocalRuntimeGuard:
    def __init__(self,cfg,epoch,*,proc=Path('/proc')):
        if not epoch:raise OwnerExportError('local_observer_epoch_required')
        self.cfg,self.epoch,self.proc=cfg,epoch,Path(proc)
        self.guard=cfg['opencode']['owner_export']['runtime_guard']
        self.database=Path(cfg['opencode']['db'])
        self.store=Path(cfg['state_dir'])/'store.db'
        self.lock=threading.RLock();self._exe_cache={}

    def _process(self,record):
        pid=record.get('pid')
        if type(pid) is not int or pid<1:raise OwnerExportError('local_observer_pid_invalid')
        proc=self.proc/str(pid)
        start=int((proc/'stat').read_text().rsplit(')',1)[1].split()[19])
        exe=proc/'exe';st=exe.stat();key=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        if key not in self._exe_cache:
            with exe.open('rb') as file:digest=hashlib.file_digest(file,'sha256').hexdigest()
            after=exe.stat()
            if key!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise OwnerExportError('local_observer_executable_changed')
            self._exe_cache={key:digest}
        db=self.database.stat()
        if not any(self._fd_matches(fd,db) for fd in (proc/'fd').iterdir()):
            raise OwnerExportError('local_observer_database_not_open')
        return {'pid':pid,'start_ticks':start,'exe_sha256':self._exe_cache[key],
            'native_database':str(self.database),'native_database_device':db.st_dev,
            'native_database_inode':db.st_ino,'service_generation':record.get('id')}

    @staticmethod
    def _fd_matches(fd,db):
        try:st=fd.stat();return (st.st_dev,st.st_ino)==(db.st_dev,db.st_ino)
        except FileNotFoundError:return False

    def _pin(self,reference):
        value,raw=private_json(reference.get('path',''),32*1024*1024)
        if hashlib.sha256(raw).hexdigest()!=reference.get('sha256'):
            raise OwnerExportError('local_observer_qualification_pin_changed')
        return value

    def _continuation(self,current,policy,sids):
        if owner_fields(self.epoch['owner'])==current:return
        if not self.guard.get('continuation'):raise OwnerExportError('local_observer_current_owner_unqualified')
        continuation,_=private_json(self.guard.get('continuation',''),32*1024*1024)
        origin=continuation.get('origin') or {}
        statuses={'engineering-memory-owner-continuation/v2':'PASS_OWNER_CONTINUATION',
            'engineering-memory-owner-continuation/v4':'PASS_OWNER_CONTINUATION_WITH_GAP',
            'engineering-memory-owner-continuation/v5':'PASS_OWNER_MIGRATION_WITH_LEGACY_BOUNDARY'}
        if (continuation.get('schema') not in ('engineering-memory-owner-continuation/v2','engineering-memory-owner-continuation/v4','engineering-memory-owner-continuation/v5')
                or continuation.get('status') not in ('PASS_OWNER_CONTINUATION','PASS_OWNER_CONTINUATION_WITH_GAP','PASS_OWNER_MIGRATION_WITH_LEGACY_BOUNDARY')
                or continuation.get('status')!=statuses.get(continuation.get('schema'))
                or {k:origin.get(k) for k in ('epoch_id','receipt_sha256','t0_unix_ms')}!={k:self.epoch[k] for k in ('epoch_id','receipt_sha256','t0_unix_ms')}
                or origin.get('path')!=policy['environment']['OPENCODE_OWNER_EVIDENCE_EPOCH']
                or origin.get('file_sha256')!=policy['files'][origin['path']]
                or owner_fields(continuation.get('current_owner') or {})!=current):
            raise OwnerExportError('local_observer_current_owner_unqualified')
        preservation=continuation.get('preservation') or {}
        for prefix in ('evidence','native_journal_heads'):
            before=preservation.get(prefix+'_before_sha256')
            if (not isinstance(before,str) or not re.fullmatch(r'[a-f0-9]{64}',before)
                    or before!=preservation.get(prefix+'_after_sha256')):
                raise OwnerExportError('local_observer_history_not_preserved')
        if (type(preservation.get('evidence_count_before')) is not int or preservation['evidence_count_before']<0
                or preservation.get('evidence_count_before')!=preservation.get('evidence_count_after')):
            raise OwnerExportError('local_observer_history_not_preserved')
        store=continuation.get('memory_store') or {};st=self.store.stat()
        with sqlite3.connect(self.store.as_uri()+'?mode=ro',uri=True) as db:
            row=db.execute("SELECT value FROM meta WHERE key='trusted_epoch'").fetchone()
        if (store.get('path')!=str(self.store) or store.get('device')!=st.st_dev or store.get('inode')!=st.st_ino
                or not row or json.loads(row[0])!=self.epoch
                or hashlib.sha256(row[0].encode()).hexdigest()!=store.get('trusted_epoch_sha256')):
            raise OwnerExportError('local_observer_store_binding_changed')
        qualification=continuation.get('qualification') or {}
        proof=self._pin(qualification.get('recovery_owner') or {})
        freeze=self._pin(qualification.get('source_freeze') or {})
        if (not isinstance(freeze.get('status'),str) or not freeze['status'].startswith('PASS_')
                or freeze.get('binary_sha256')!=current['exe_sha256']):
            raise OwnerExportError('local_observer_source_unqualified')
        v4=continuation['schema'].endswith('/v4')
        v5=continuation['schema'].endswith('/v5')
        expected='PASS_OWNER_MIGRATION_QUALIFICATION' if v5 else 'PASS_OWNER_RECOVERY_WITH_GAP' if v4 else 'PASS_MAINTENANCE_OWNER_QUALIFICATION'
        if (proof.get('status')!=expected or owner_fields(proof.get('new_owner') or {})!=current
                or proof.get('epoch_file_sha256')!=origin['file_sha256']
                or proof.get('source_freeze_sha256')!=(qualification.get('source_freeze') or {}).get('sha256')
                or proof.get('preservation')!=preservation):
            raise OwnerExportError('local_observer_recovery_unqualified')
        if v5:
            self._legacy_boundary(continuation,proof,freeze,current,sids)
        if v4:
            gap=continuation.get('gap') or {}
            previous=self._pin(continuation.get('previous') or {})
            if (continuation['status']!='PASS_OWNER_CONTINUATION_WITH_GAP'
                    or previous.get('origin')!=origin or previous.get('status') not in ('PASS_OWNER_CONTINUATION','PASS_OWNER_CONTINUATION_WITH_GAP')
                    or owner_fields(previous.get('current_owner') or {})!=owner_fields(continuation.get('previous_owner') or {})
                    or owner_fields(proof.get('old_owner') or {})!=owner_fields(continuation.get('previous_owner') or {})
                    or not isinstance(continuation.get('observed_unarmed_owner'),dict)
                    or owner_fields(gap.get('unarmed_owner') or {})!=owner_fields(continuation['observed_unarmed_owner'])
                    or owner_fields(proof.get('observed_unarmed_owner') or {})!=owner_fields(continuation['observed_unarmed_owner'])
                    or type(gap.get('from_unix_ms')) is not int or type(gap.get('until_unix_ms')) is not int
                    or not 0<gap['from_unix_ms']<gap['until_unix_ms']
                    or gap.get('coverage')!='NOT_PROVEN'
                    or not isinstance(gap.get('affected_session_ids'),list)
                    or not all(isinstance(sid,str) and re.fullmatch(r'ses_[A-Za-z0-9_-]{1,128}',sid) for sid in gap['affected_session_ids'])
                    or proof.get('gap')!=gap):
                raise OwnerExportError('local_observer_gap_binding_invalid')
            audit=self._pin(gap.get('audit') or {})
            audit_gap=audit.get('gap') or {}
            if (audit.get('schema')!='engmem.unarmed-observer-gap-audit/v1'
                    or audit.get('status')!='GAP_UNOBSERVED_WINDOW'
                    or {key:audit_gap.get(key) for key in ('from_unix_ms','until_unix_ms','coverage','affected_session_ids')}
                        !={key:gap[key] for key in ('from_unix_ms','until_unix_ms','coverage','affected_session_ids')}
                    or owner_fields(audit.get('observed_unarmed_owner') or {})!=owner_fields(continuation['observed_unarmed_owner'])
                    or audit.get('epoch')!={key:self.epoch[key] for key in ('epoch_id','t0_unix_ms','receipt_sha256')}):
                raise OwnerExportError('local_observer_gap_audit_invalid')
            intermediates=continuation.get('observed_intermediate_owners')
            if intermediates is not None:
                if (not isinstance(intermediates,list) or not 0<len(intermediates)<=16
                        or not all(isinstance(item,dict) for item in intermediates)
                        or proof.get('observed_intermediate_owners')!=intermediates
                        or audit.get('observed_intermediate_owners')!=intermediates
                        or owner_fields(proof.get('handoff_owner') or {})!=owner_fields(intermediates[-1].get('owner') or {})):
                    raise OwnerExportError('local_observer_intermediate_binding_invalid')
                seen=set()
                for item in intermediates:
                    if (not isinstance(item,dict) or item.get('observer_armed') is not True
                            or not isinstance(item.get('owner'),dict)
                            or any(value is None for value in owner_fields(item['owner']).values())
                            or any(item['owner'].get(key)!=current.get(key) for key in
                                ('native_database','native_database_device','native_database_inode'))):
                        raise OwnerExportError('local_observer_intermediate_binding_invalid')
                    owner=owner_fields(item['owner']);identity=(owner['pid'],owner['start_ticks'])
                    if identity in seen or owner==owner_fields(continuation['observed_unarmed_owner']):
                        raise OwnerExportError('local_observer_intermediate_binding_invalid')
                    seen.add(identity)
                    observed=self._pin(item.get('evidence') or {})
                    if (observed.get('schema')!='engmem.observed-owner/v1'
                            or observed.get('status')!='OBSERVED_ARMED_UNQUALIFIED_OWNER'
                            or owner_fields(observed.get('owner') or {})!=owner
                            or observed.get('observer_armed') is not True
                            or observed.get('coverage')!='NOT_PROVEN'
                            or observed.get('epoch')!={key:self.epoch[key] for key in ('epoch_id','t0_unix_ms','receipt_sha256')}):
                        raise OwnerExportError('local_observer_intermediate_evidence_invalid')
            if set(sids)&set(gap['affected_session_ids']):raise OwnerExportError('local_observer_unobserved_session_gap')

    def _legacy_boundary(self,continuation,proof,freeze,current,sids):
        """Activate a new live fence while preserving existing raw history rules.

        This is an explicit transition from an unfenced runtime. It never asserts
        a continuous chain of historical PIDs or silently quarantines that bank.
        """
        boundary=continuation.get('legacy_boundary') or {}
        if (continuation.get('status')!='PASS_OWNER_MIGRATION_WITH_LEGACY_BOUNDARY'
                or boundary.get('schema')!='engmem.legacy-runtime-boundary/v1'
                or boundary.get('kind')!='FIRST_LIVE_RUNTIME_GUARD_ACTIVATION'
                or boundary.get('prior_live_owner_continuity')!='NOT_PROVEN'
                or boundary.get('historical_reader_semantics')!='PRESERVED_RAW_JOURNAL_ADMISSION'
                or type(boundary.get('activated_at_unix_ms')) is not int
                or boundary['activated_at_unix_ms']<self.epoch['t0_unix_ms']
                or proof.get('legacy_boundary')!=boundary
                or not isinstance(boundary.get('affected_session_ids'),list)
                or any(not isinstance(sid,str) or not re.fullmatch(r'ses_[A-Za-z0-9_-]{1,128}',sid) for sid in boundary['affected_session_ids'])):
            raise OwnerExportError('local_observer_legacy_boundary_invalid')
        historical=boundary.get('original_qualification') or {}
        for name,status in (('canary','PASS_PRODUCTION_CANARY'),('sop','PASS_PRODUCTION_SOP')):
            value=self._pin(historical.get(name) or {})
            origin=value.get('owner') or {}
            if (value.get('status')!=status or value.get('epoch_id')!=self.epoch['epoch_id']
                    or value.get('artifact_manifest_sha256')!=(self.epoch.get('memory_release') or {}).get('manifest_sha256')
                    or any(origin.get(key)!=self.epoch['owner'].get(key) for key in ('pid','start_ticks','exe_sha256'))):
                raise OwnerExportError('local_observer_original_qualification_invalid')
        baseline=self._pin(boundary.get('reader_baseline') or {})
        if (baseline.get('schema')!='opencode.memory.legacy-reader-baseline/v1'
                or baseline.get('status')!='PASS_PRESERVED_ORIGINAL_RAW_READER_SEMANTICS'
                or baseline.get('epoch_id')!=self.epoch['epoch_id']
                or baseline.get('namespace')!=self.epoch['hindsight_namespace']
                or baseline.get('memory_store')!=continuation.get('memory_store')
                or baseline.get('affected_session_ids')!=boundary['affected_session_ids']):
            raise OwnerExportError('local_observer_legacy_reader_baseline_invalid')
        artifact=freeze.get('memory_artifact') or {}
        root=Path(__file__).resolve().parents[2]
        if artifact.get('root')!=str(root):raise OwnerExportError('local_observer_memory_source_unqualified')
        raw=(root/'MANIFEST.json').read_bytes()
        if hashlib.sha256(raw).hexdigest()!=artifact.get('manifestSha256'):
            raise OwnerExportError('local_observer_memory_source_unqualified')
        manifest=json.loads(raw)
        for relative in ('engmem/sources/local_runtime.py','engmem/sources/owner.py'):
            if hashlib.sha256((root/relative).read_bytes()).hexdigest()!=manifest['files'].get(relative):
                raise OwnerExportError('local_observer_memory_source_unqualified')
        if set(sids)&set(boundary['affected_session_ids']):
            raise OwnerExportError('local_observer_existing_history_gap')

    def check(self,sids):
        with self.lock:
            try:
                record,raw=private_json(self.cfg['opencode']['registry'],65536)
                current=self._process(record)
                policy,_=private_json(self.guard['policy'])
                if (policy.get('schema')!='opencode.owner-environment/v1' or policy.get('database')!=str(self.database)
                        or self.database.resolve(strict=True)!=self.database):
                    raise OwnerExportError('local_observer_policy_database_changed')
                values=policy.get('environment') or {};files=policy.get('files') or {}
                if set(values)!=KEYS or values.get('OPENCODE_OWNER_EVIDENCE')!='1' or set(files)!={v for k,v in values.items() if k!='OPENCODE_OWNER_EVIDENCE'}:
                    raise OwnerExportError('local_observer_policy_invalid')
                env=dict(item.split(b'=',1) for item in (self.proc/str(current['pid'])/'environ').read_bytes().split(b'\0') if b'=' in item)
                if any(env.get(key.encode())!=value.encode() for key,value in values.items()):
                    raise OwnerExportError('local_observer_not_armed')
                for filename,digest in files.items():
                    value,file_raw=private_json(filename,32*1024*1024)
                    if hashlib.sha256(file_raw).hexdigest()!=digest:raise OwnerExportError('local_observer_input_changed')
                    if filename==values['OPENCODE_OWNER_EVIDENCE_EPOCH'] and value!=self.epoch:
                        raise OwnerExportError('local_observer_epoch_changed')
                origin=self.epoch['owner']
                if (current['native_database']!=origin.get('native_database') or current['native_database_device']!=origin.get('native_database_device')
                        or current['native_database_inode']!=origin.get('native_database_inode')
                        or files[values['OPENCODE_OWNER_EVIDENCE_BINDINGS']]!=origin.get('scope_bindings_sha256')
                        or files[values['OPENCODE_OWNER_EVIDENCE_VALIDATORS']]!=origin.get('operator_binding_sha256')):
                    raise OwnerExportError('local_observer_origin_changed')
                self._continuation(current,policy,sids)
                fresh,fresh_raw=private_json(self.cfg['opencode']['registry'],65536)
                if fresh_raw!=raw or self._process(fresh)!=current:raise OwnerExportError('local_observer_changed_during_read')
            except OwnerExportError:raise
            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
                raise OwnerExportError('local_observer_unavailable') from None
