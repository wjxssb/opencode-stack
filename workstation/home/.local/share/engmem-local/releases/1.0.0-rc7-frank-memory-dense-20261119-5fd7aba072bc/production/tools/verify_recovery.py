"""Restore the local half of a recovery bundle into a new isolated directory.

PG and Tencent SDK service restoration are separate actual container receipts;
this file never claims those tests or overwrites a running component.
"""
import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

spec=importlib.util.spec_from_file_location('snapshot_tools',Path(__file__).with_name('full_snapshot.py'))
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
from engmem.job_budget import JobLedger,JobStopped
from engmem.llmgate import Ledger
from engmem.coordinator import revision
from engmem import epoch as E
from engmem.sources.owner import ACPReader,OwnerSnapshotReader
from engmem.sources import owner as owner_module
from engmem.store import Store


def bundled_bindings(bundle,cfg,receipt):
    """Restore authority comes from inventoried bundle bytes, never old paths."""
    epoch=E.load(bundle/'epoch.json')
    configured=cfg.get('trusted_memory_epoch')
    if isinstance(configured,dict):
        if E.validate(configured)!=epoch:raise ValueError('inline_epoch_bundle_mismatch')
    elif not isinstance(configured,str) or not configured:
        raise ValueError('original_epoch_binding_missing')
    if (epoch['epoch_id']!=receipt['epoch_id']
        or epoch['receipt_sha256']!=receipt['epoch_receipt_sha256']):
        raise ValueError('epoch_binding_mismatch')
    acp=cfg['opencode']['owner_export']['acp']
    artifacts={}
    for name,expected in (('bun',acp['executable_sha256']),('owner-helper.js',acp['helper_sha256'])):
        path=module.ordinary_file(bundle/'artifacts'/name)
        component=receipt['components'].get('artifact:'+name) or {}
        if component.get('sha256')!=expected or module.sha(path)!=expected:
            raise ValueError('bundled_owner_artifact_binding_mismatch')
        artifacts[name]=path
    return epoch,acp,artifacts


def restore_owner_artifacts(target,artifacts):
    directory=target/'artifacts';directory.mkdir(mode=0o700)
    restored={}
    for name,source in artifacts.items():
        destination=directory/name;module.copy_file(source,destination)
        destination.chmod(0o500 if name=='bun' else 0o400)
        if module.sha(source)!=module.sha(destination):raise ValueError('restored_owner_artifact_mismatch')
        restored[name]=destination
    return restored


class RestoredOwnerOutput:
    """Strict original logical locator -> inventoried physical copy mapping.

    No original path is opened and no journal or producer receipt is rewritten.
    The unchanged full_output validator retains producer bytes/hash/budget rules.
    """
    def __init__(self,original_root,restored_root,validator=None):
        self.original_root=self.logical_path(original_root)
        self.restored_root=Path(restored_root).absolute()
        if (self.restored_root.resolve()!=self.restored_root or self.restored_root.is_symlink()
            or not self.restored_root.is_dir()):raise ValueError('physical_restored_output_root_required')
        self.validator=validator or owner_module.full_output

    @staticmethod
    def logical_path(value):
        if not isinstance(value,(str,Path)):raise owner_module.OwnerExportError('original_output_path_invalid')
        text=str(value);p=Path(text)
        if not p.is_absolute() or '..' in p.parts or '\x00' in text or p.as_posix()!=text:
            raise owner_module.OwnerExportError('original_output_path_invalid')
        return p

    def __call__(self,metadata,*,output_root,maximum=owner_module.MAX_BODY):
        if Path(output_root).absolute()!=self.restored_root:
            raise owner_module.OwnerExportError('recovery_output_root_mismatch')
        original=self.logical_path(metadata.get('outputPath'))
        try:relative=original.relative_to(self.original_root)
        except ValueError:raise owner_module.OwnerExportError('full_output_path_outside_original_owner') from None
        if str(relative)=='.':raise owner_module.OwnerExportError('full_output_file_locator_required')
        # Only the transient resolver argument changes. Original receipt and
        # canonical source hash remain untouched; read_bound rejects symlinks.
        mapped={**metadata,'outputPath':str(self.restored_root/relative)}
        return self.validator(mapped,output_root=self.restored_root,maximum=maximum)


@contextmanager
def restored_output_mapping(original_root,restored_root):
    previous=owner_module.full_output
    owner_module.full_output=RestoredOwnerOutput(original_root,restored_root,previous)
    try:yield
    finally:owner_module.full_output=previous


def captured_output_receipts(snapshot):
    """Count validated owner-captured material, never an unavailable original."""
    receipts=[]
    for item in snapshot.get('privacy_inputs',[]):
        if not isinstance(item,dict) or item.get('kind')!='native_full_output':continue
        if item.get('independent_evidence') is not False or item.get('privacy_admission_required') is not True or item.get('content_bytes') is not None:
            continue
        raw=item['text'].encode('utf8')
        if len(raw)!=item['bytes'] or owner_module.digest_bytes(raw)!=item['sha256']:
            raise ValueError('restored_captured_material_receipt_mismatch')
        receipts.append({'sha256':item['sha256'],'bytes':item['bytes']})
    return receipts


def verify(bundle,destination):
    os.umask(0o077)
    bundle=Path(bundle).absolute();target=Path(destination).absolute()
    if bundle.resolve()!=bundle or target.exists() or target.parent.resolve()!=target.parent:
        raise ValueError('fresh_physical_recovery_target_required')
    manifest=json.loads((bundle/'private-manifest.json').read_text())
    expected=manifest['files'];actual=module.file_tree(bundle)
    for name in ('private-manifest.json','receipt.json'):actual.pop(name,None)
    if actual!=expected:raise ValueError('recovery_bundle_hash_mismatch')
    receipt=json.loads((bundle/'receipt.json').read_text());cfg=json.loads((bundle/'configuration.json').read_text())
    epoch,acp,artifacts=bundled_bindings(bundle,cfg,receipt)
    target.mkdir(mode=0o700,parents=True)
    copied_artifacts=restore_owner_artifacts(target,artifacts)
    restored=[]
    for name,component in receipt['components'].items():
        if 'tables' not in component:continue
        src=bundle/(name+'.db');dst=target/(name+'.db')
        module.copy_file(src,dst)
        if module.sql_fingerprint(dst)!=component['tables'] or module.sha(dst)!=component['sha256']:
            raise ValueError('restored_database_mismatch')
        restored.append(name)
    for name in ('owner_acp','owner_tool_output','tencent_resources'):
        if (bundle/name).is_dir():module.copy_tree(bundle/name,target/name)
        elif receipt['components'].get(name,{}).get('source_directory_absent'):
            (target/name).mkdir(mode=0o700)
    store=Store(target/'canonical.db',readonly=True)
    try:
        store.bind_trusted_epoch(epoch,verify_only=True)
        acp_reader=ACPReader(copied_artifacts['bun'],copied_artifacts['owner-helper.js'],target/'owner_acp',
                helper_sha256=acp['helper_sha256'],executable_sha256=acp['executable_sha256'],maximum=acp.get('maximum',33554432))
        acp_reader._artifacts()
        reader=OwnerSnapshotReader(target/'owner.db',epoch=epoch,
            acp_reader=acp_reader,
            output_root=target/'owner_tool_output')
        owner_checks=[]
        captured=[]
        with restored_output_mapping(cfg['opencode']['owner_export']['output_root'],target/'owner_tool_output'):
            for row in store.q("SELECT session_id,owner_revision,state,reason FROM admission WHERE trust_epoch_id=? ORDER BY session_id",(epoch['epoch_id'],)):
                try:snap=reader.snapshot(row[0])
                except Exception as exc:
                    if row[2]!='GAP' or row[1]:raise ValueError('restored_owner_replay_unavailable') from None
                    owner_checks.append({'session_id':row[0],'admission_state':'GAP','reason':row[3],
                        'replay_status':'EXPLICIT_GAP_REMAINS_DENIED','error_type':type(exc).__name__})
                    continue
                current_revision=revision(snap)
                if row[1] and current_revision!=row[1]:raise ValueError('restored_owner_watermark_mismatch')
                if row[2]=='CURRENT' and (snap['gaps'] or not snap['privacy_complete']):
                    raise ValueError('restored_owner_watermark_not_current')
                material=captured_output_receipts(snap);captured.extend(material)
                owner_checks.append({'session_id':row[0],'revision':current_revision,'admission_state':row[2],
                    'reason':row[3],'source_gaps':sorted(set(g['code'] for g in snap['gaps'])),
                    'privacy_complete':snap['privacy_complete'],'captured_full_output_occurrences':len(material),
                    'canonical_admission_unchanged':True,'replay_status':'REPLAYED'})
    finally:store.close()
    jobs=JobLedger(target/'jobs.db',allowed_root=target)
    if jobs.summary()!=receipt['job_budget_before']:raise ValueError('restored_job_totals_mismatch')
    with sqlite3.connect(target/'jobs.db') as jobdb:job_ids=jobdb.execute('SELECT job_id FROM jobs').fetchall()
    for row in job_ids:
        job=jobs.get(row[0])
        try:jobs.checkpoint(row[0])
        except JobStopped:pass
        else:raise ValueError('restored_terminal_job_reopened')
        altered={**job['spec']['limits'],'max_calls':job['spec']['limits']['max_calls']+1}
        try:jobs.create(row[0],job['bank_id'],job['kind'],altered,job['request_hash'],scope_hash=job['spec']['scope_hash'])
        except ValueError:pass
        else:raise ValueError('restored_job_limit_increased')
    g=cfg['llm_gate'];gd=target/'gate';gd.mkdir(mode=0o700)
    module.copy_file(bundle/'global_budget.db',gd/'llm-gate-ledger.sqlite3')
    gate=Ledger(gd/'llm-gate-ledger.jsonl',g['daily_token_budget'],g.get('max_requests'))
    if module.sql_fingerprint(gd/'llm-gate-ledger.sqlite3')!=receipt['components']['global_budget']['tables']:
        raise ValueError('restored_global_reservations_mutated')
    result={'schema':'engineering-memory-local-restore/1','status':'PASS_LOCAL_DATABASES_OWNER_CAS_AND_BUDGETS',
        'epoch_id':epoch['epoch_id'],'restored_databases':restored,'owner_watermarks':owner_checks,
        'owner_helper_from_bundle':True,'epoch_from_bundle':True,'full_output_uses_copied_root':True,
        'captured_full_output_material':{'occurrences':len(captured),'unique_receipts':
            [{'sha256':h,'bytes':b} for h,b in sorted(set((x['sha256'],x['bytes']) for x in captured))],
            'whole_original_stdout_proven':False},
        'global_budget_remaining':gate.remaining(),'global_requests_remaining':gate.requests_remaining(),
        'immutable_job_limits':True,'job_budget':jobs.summary(),'postgres_service_restore':'REQUIRES_SEPARATE_ACTUAL_RECEIPT',
        'tencent_sdk_service_restore':'REQUIRES_SEPARATE_ACTUAL_RECEIPT','model_calls':0,'production_restored':False}
    module.private_json(target/'result.json',result)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--bundle',required=True);parser.add_argument('--destination',required=True)
    a=parser.parse_args()
    try:print(json.dumps(verify(a.bundle,a.destination)))
    except Exception as exc:print(json.dumps({'status':'FAIL_LOCAL_RESTORE','error_type':type(exc).__name__}));sys.exit(1)
