"""Fresh PG restore drill; never restores over the source or starts an API.

With --bundle, source identity and database/job bindings come from the private
full snapshot. The no-bundle candidate default is retained. One new isolated PG
container is started and stopped, without host ports, API or model connectivity.
"""
from datetime import datetime,timezone
import argparse
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[3];sys.path.insert(0,str(ROOT))
from engmem.job_budget import JobLedger,JobStopped
BASE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('full_snapshot',ROOT/'production/tools/full_snapshot.py')
snapshot_tool=importlib.util.module_from_spec(spec);spec.loader.exec_module(snapshot_tool)
PG='pgvector/pgvector@sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3'
NETWORK='engmem-attempt4-restore'
NAME='engmem-attempt4-restore-pg'


def command(args,**kwargs):
    return subprocess.run(args,check=True,stderr=subprocess.PIPE,timeout=90,**kwargs)


def inspect(name):return json.loads(command(['docker','inspect',name],stdout=subprocess.PIPE,text=True).stdout)[0]


def sql(cid,query):
    return command(['docker','exec','-i',cid,'psql','-X','-A','-t','-v','ON_ERROR_STOP=1','-U','attempt4','-d','attempt4'],input=query,text=True,stdout=subprocess.PIPE).stdout.strip()


def fingerprint(cid,user='attempt4',database='attempt4'):
    return snapshot_tool.postgres_fingerprint(cid,user,database)


def bundle_descriptor(bundle):
    """Validate bytes and explicit identity before any Docker or database calls."""
    bundle=Path(bundle).absolute()
    if bundle.resolve()!=bundle:raise ValueError('ordinary_bundle_required')
    manifest=json.loads((bundle/'private-manifest.json').read_text())
    actual=snapshot_tool.file_tree(bundle);expected=manifest['files']
    if any(actual.get(name)!=digest for name,digest in expected.items()):
        raise ValueError('recovery_bundle_changed')
    if set(actual)-set(expected)!={'receipt.json','private-manifest.json'}:
        raise ValueError('unexpected_recovery_bundle_file')
    receipt=json.loads((bundle/'receipt.json').read_text())
    cfg=json.loads((bundle/'configuration.json').read_text())
    h=cfg['hindsight'];recovery=cfg['full_recovery'];pg=receipt['components']['hindsight_postgres']
    user=h['postgres_user'];database=h['postgres_database']
    if not all(isinstance(value,str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,62}',value)
               for value in (user,database)):
        raise ValueError('postgres_identifier_required')
    candidate=(h['postgres_container']=='engmem-attempt4-model-pg' and user==database=='attempt4')
    image=recovery.get('postgres_image',PG if candidate else None)
    labels=recovery.get('postgres_owner_labels',{'engmem.attempt':'attempt4-model'} if candidate else None)
    if image!=PG or not isinstance(labels,dict) or not labels or not all(
        isinstance(k,str) and isinstance(v,str) and k.startswith('engmem.') and v
        and len(k)<100 and len(v)<200 and '\n' not in k+v for k,v in labels.items()):
        raise ValueError('pinned_postgres_image_and_owner_labels_required')
    if not re.fullmatch(r'[a-f0-9]{64}',pg['container_id']) or not re.fullmatch(r'sha256:[a-f0-9]{64}',pg['image_sha256']):
        raise ValueError('complete_postgres_runtime_identity_required')
    if recovery['postgres_image_sha256']!=pg['image_sha256']:
        raise ValueError('postgres_image_receipt_binding_mismatch')
    if snapshot_tool.sha(bundle/'hindsight.dump')!=pg['dump_sha256']:
        raise ValueError('snapshot_dump_hash_changed')
    gate=cfg['llm_gate']
    if not gate.get('job_ledger_path') or not gate.get('job_ledger_root'):
        raise ValueError('original_job_bindings_required')
    return {'bundle':bundle,'configuration':cfg,'receipt':receipt,'postgres':pg,
            'user':user,'database':database,'image':image,'owner_labels':labels}


def require_source(source,descriptor):
    pg=descriptor['postgres']
    if (source['Id']!=pg['container_id'] or source['Image']!=pg['image_sha256']
        or source['Config']['Image']!=descriptor['image'] or not source['State']['Running']
        or descriptor['configuration']['hindsight']['postgres_container'] not in (source['Id'],source['Name'].lstrip('/'))
        or any(source['Config'].get('Labels',{}).get(k)!=v for k,v in descriptor['owner_labels'].items())):
        raise ValueError('source_pg_identity_mismatch')


def sqlite_snapshot(path,destination):
    with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as src,sqlite3.connect(destination) as dst:src.backup(dst)
    destination.chmod(0o600)


def sqlite_records(path):
    with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as db:
        return {table:db.execute('SELECT * FROM '+table+' ORDER BY '+key).fetchall() for table,key in [('jobs','job_id'),('rounds','round_id'),('calls','reservation_id'),('job_events','sequence')]}


def run(bundle=None):
    os.umask(0o077)
    descriptor=bundle_descriptor(bundle) if bundle else None
    cfg=(descriptor['configuration'] if descriptor else json.loads((ROOT/'production/attempt4/model/private/gate-config.json').read_text()))['llm_gate']
    user=descriptor['user'] if descriptor else 'attempt4';database=descriptor['database'] if descriptor else 'attempt4'
    image=descriptor['image'] if descriptor else PG
    jobs=JobLedger(cfg['job_ledger_path'],allowed_root=cfg['job_ledger_root']);before_jobs=jobs.summary()
    if before_jobs['states'].get('ACTIVE',0) or before_jobs['inflight_calls']:raise ValueError('jobs_must_be_quiescent')
    source=inspect(descriptor['postgres']['container_id'] if descriptor else 'engmem-attempt4-model-pg')
    if descriptor:require_source(source,descriptor)
    elif source['Config']['Image']!=PG or source['Config']['Labels'].get('engmem.attempt')!='attempt4-model' or not source['State']['Running']:raise ValueError('source_pg_identity_mismatch')
    run_id=uuid.uuid4().hex[:12];target_name=NAME+'-'+run_id[:8];target_network=NETWORK+'-'+run_id[:8]
    if command(['docker','ps','-aq','--filter','name=^/'+target_name+'$'],stdout=subprocess.PIPE,text=True).stdout.strip():raise ValueError('restore_container_already_exists')
    if target_network in command(['docker','network','ls','--format','{{.Name}}'],stdout=subprocess.PIPE,text=True).stdout.splitlines():raise ValueError('restore_network_already_exists')
    out=BASE/'model'/'restore-runs'/run_id;private=out/'private';private.mkdir(parents=True,mode=0o700)
    report={'run_id':run_id,'started':datetime.now(timezone.utc).isoformat(),'source_container_id':source['Id'],'source_image':source['Image'],'source_database':database,'source_user':user,'real_model_calls':0,'api_started':False,'restores_over_production':False,'jobs_before':before_jobs}
    def save():(out/'result.json').write_text(json.dumps(report,indent=2)+'\n')
    save();created=None;before=None;live_rows=None
    try:
        before=fingerprint(source['Id'],user,database);report['source_tables']=before
        dump=private/'hindsight.dump'
        if bundle:
            bundle=descriptor['bundle'];pg=descriptor['postgres']
            if pg['container_id']!=source['Id'] or pg['image_sha256']!=source['Image'] or pg['row_fingerprints']!=before:
                raise ValueError('snapshot_postgres_binding_or_rows_changed')
            snapshot_tool.copy_file(bundle/'hindsight.dump',dump)
            if snapshot_tool.sha(dump)!=pg['dump_sha256']:raise ValueError('snapshot_dump_hash_changed')
            report.update(full_recovery_bundle=str(bundle),full_recovery_receipt_sha256=snapshot_tool.sha(bundle/'receipt.json'))
        else:
            with dump.open('xb') as f:command(['docker','exec',source['Id'],'pg_dump','-U',user,'-d',database,'-Fc'],stdout=f)
        report['dump_sha256']=hashlib.sha256(dump.read_bytes()).hexdigest();report['dump_bytes']=dump.stat().st_size
        snapshot=private/'jobs.db'
        if bundle:snapshot_tool.copy_file(bundle/'jobs.db',snapshot)
        else:sqlite_snapshot(jobs.path,snapshot)
        live_rows=sqlite_records(jobs.path);snapshot_rows=sqlite_records(snapshot)
        if live_rows!=snapshot_rows or before!=fingerprint(source['Id'],user,database):raise ValueError('source_changed_during_backup')
        env=private/'restore.env';env.write_text('POSTGRES_USER='+user+'\nPOSTGRES_DB='+database+'\nPOSTGRES_PASSWORD='+secrets.token_hex(32)+'\n')
        data=private/'pg';data.mkdir(mode=0o700)
        command(['docker','network','create','--internal','--label','engmem.attempt=attempt4-restore',target_network],stdout=subprocess.DEVNULL)
        created=command(['docker','run','-d','--pull=never','--name',target_name,'--label','engmem.attempt=attempt4-restore','--label','engmem.restore='+run_id,'--network',target_network,'--cpus','.5','--memory','384m','--memory-swap','384m','--pids-limit','128','--security-opt','no-new-privileges:true','--env-file',str(env),'-v',str(data)+':/var/lib/postgresql/data',image],stdout=subprocess.PIPE,text=True).stdout.strip()
        target=inspect(created)
        if target['Image']!=source['Image'] or target['Config']['Labels'].get('engmem.attempt')!='attempt4-restore':raise ValueError('restore_pg_identity_mismatch')
        deadline=time.monotonic()+45
        while time.monotonic()<deadline:
            # The image's temporary init server listens on Unix sockets before
            # POSTGRES_DB exists. TCP readiness identifies the final server.
            probe=subprocess.run(['docker','exec',created,'pg_isready','-h','127.0.0.1','-U',user,'-d',database],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=3)
            if probe.returncode==0:break
            time.sleep(.3)
        else:raise TimeoutError('restore_pg_not_ready')
        # Clean only this new, exact restore container; never issue clean/drop
        # against source PG.
        with dump.open('rb') as f,(private/'pg-restore.stderr').open('wb') as err:
            restored_command=subprocess.run(['docker','exec','-i',created,'pg_restore','-U',user,'-d',database,'--exit-on-error','--no-owner'],stdin=f,stdout=subprocess.DEVNULL,stderr=err,timeout=90)
        if restored_command.returncode:raise RuntimeError('pg_restore_failed')
        restored=fingerprint(created,user,database)
        if restored!=before:raise ValueError('restored_table_digest_mismatch')
        restored_jobs=JobLedger(snapshot,allowed_root=private)
        if restored_jobs.summary()!=before_jobs:raise ValueError('restored_job_totals_changed')
        ids=[r[0] for r in snapshot_rows['jobs']]
        for jid in ids:
            r=restored_jobs.get(jid)
            if r['status'] in ('COMPLETED','AMBIGUOUS','CANCELLED','BUDGET_EXHAUSTED','FAILED'):
                try:restored_jobs.checkpoint(jid)
                except JobStopped:pass
                else:raise ValueError('restored_terminal_job_reopened')
            limits={**r['spec']['limits'],'max_calls':r['spec']['limits']['max_calls']+1}
            try:restored_jobs.create(jid,r['bank_id'],r['kind'],limits,r['request_hash'],scope_hash=r['spec']['scope_hash'])
            except ValueError:pass
            else:raise ValueError('restored_job_budget_increased')
        if sqlite_records(snapshot)!=snapshot_rows:raise ValueError('job_snapshot_mutated')
        if jobs.summary()!=before_jobs:raise ValueError('live_job_activity_during_drill')
        report.update(status='PASS_POPULATED_PG_AND_JOB_RESTORE',restored_tables=restored,restored_container_id=created,restored_image=target['Image'],jobs_after_restore=restored_jobs.summary(),job_rows_exact=True,terminal_jobs_cannot_reopen=True,immutable_limits_cannot_refund=True,restore_no_api=True,restored_table_count=len(restored))
    except BaseException as exc:
        report['status']='FAIL_RESTORE_QUALIFICATION';report['error_type']=type(exc).__name__
        # Never emit stderr: DB/client errors can contain environment values.
        raise RuntimeError('restore_qualification_failed:'+type(exc).__name__) from None
    finally:
        if created:
            target=inspect(created)
            if target['Id']==created and target['Image']==source['Image'] and target['Config']['Labels'].get('engmem.attempt')=='attempt4-restore' and target['Config']['Labels'].get('engmem.restore')==run_id:
                command(['docker','stop','-t','10',created],stdout=subprocess.DEVNULL)
                report['restore_stopped']=not inspect(created)['State']['Running']
        final_source=inspect(source['Id'])
        if descriptor:require_source(final_source,descriptor)
        report['source_pg_untouched']=(final_source['State']['Running'] and before is not None and live_rows is not None and before==fingerprint(source['Id'],user,database) and sqlite_records(jobs.path)==live_rows);report['finished']=datetime.now(timezone.utc).isoformat();save()
        print(json.dumps({'receipt':str(out/'result.json'),'status':report.get('status'),'real_model_calls':0,'restore_stopped':report.get('restore_stopped')}))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--bundle')
    args=parser.parse_args();run(args.bundle)
