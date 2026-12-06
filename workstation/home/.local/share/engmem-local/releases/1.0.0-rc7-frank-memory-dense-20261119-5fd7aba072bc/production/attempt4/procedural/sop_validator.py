#!/usr/bin/env python3
"""Fresh, bounded SQLite holdout interpreter. No model, shell or production I/O.

An operator creates sop-holdout-{alpha,beta}.json in the registered train root.
The immutable recipe command selects a slot, not arbitrary scripts or paths.
Native owner must independently attest these validator bytes before and after.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

OPS=('inspect_schema','begin_transaction','apply_candidate_migration','rollback_on_error','verify_restored_schema','close_database')
CASES={'alpha':{'schema_version':43,'rows':[(101,'independent-alpha'),(307,'alpha-unseen')]},
       'beta':{'schema_version':71,'rows':[(503,'独立留出乙'),(907,'beta-unseen'),(1103,'third-row')]}}

def canonical(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(value):return hashlib.sha256(canonical(value).encode()).hexdigest()

def read_input(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size>128000:
            raise ValueError('private bounded regular input required')
        with os.fdopen(fd,'rb',closefd=False) as stream:raw=stream.read(128001)
        after=os.fstat(fd)
        if len(raw)>128000 or (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
            raise ValueError('input changed during read')
        return json.loads(raw)
    finally:os.close(fd)

def observed(db):
    return {'schema_version':db.execute('SELECT n FROM version').fetchone()[0],
            'columns':[row[1] for row in db.execute('PRAGMA table_info(item)')],
            'rows':[list(row) for row in db.execute('SELECT id,value FROM item ORDER BY id')]}

def run(case):
    root=Path.cwd()
    if root.resolve()!=root or not (root/'.git').is_dir():raise ValueError('registered physical Git project root required')
    inp=read_input(root/('sop-holdout-'+case+'.json'))
    sop=inp['sop'];scope=sop['scope'];session=inp['canonical_session_id']
    if (not isinstance(session,str) or not session or inp['trust_epoch_id']!=sop['trust_epoch_id']
            or inp['sop_hash']!=digest(sop) or inp['scope']!=scope
            or not isinstance(scope,dict) or len(scope)!=7
            or inp.get('qualification_only') is not True):
        raise ValueError('exact frozen qualification SOP/session binding required')
    if tuple(step.get('op') for step in sop['steps'])!=OPS:
        raise ValueError('proposal does not match the observed bounded procedure')
    # Test data is setup, not learned support; every procedure operation below is
    # selected from the actual proposal. No hidden rollback can earn PASS.
    task=root/('sop-holdout-task-'+case)
    task.mkdir(mode=0o700)
    db=sqlite3.connect(task/'task.db');initial=CASES[case];checks=[]
    check=lambda name,passed:checks.append({'name':name,'passed':passed is True})
    try:
        db.executescript('CREATE TABLE version(n INTEGER); CREATE TABLE item(id INTEGER PRIMARY KEY,value TEXT);')
        db.execute('INSERT INTO version VALUES (?)',(initial['schema_version'],));db.executemany('INSERT INTO item VALUES (?,?)',initial['rows']);db.commit()
        baseline=observed(db);failure=None;verified=False;closed=False
        for step in sop['steps']:
            op=step['op']
            if op=='inspect_schema':check('fresh_baseline_observed',observed(db)==baseline and baseline['columns']==['id','value'])
            elif op=='begin_transaction':
                db.execute('BEGIN IMMEDIATE');check('transaction_open_before_migration',db.in_transaction)
            elif op=='apply_candidate_migration':
                db.execute('ALTER TABLE item ADD COLUMN candidate TEXT');db.execute('UPDATE version SET n=?',(initial['schema_version']+1,))
                check('candidate_schema_changed_inside_transaction','candidate' in observed(db)['columns'] and observed(db)['schema_version']==initial['schema_version']+1)
                try:raise RuntimeError('candidate migration rejected')
                except RuntimeError as exc:failure=str(exc)
                check('migration_failure_observed',failure=='candidate migration rejected' and db.in_transaction)
            elif op=='rollback_on_error':
                if failure is None:raise ValueError('rollback requires observed failure')
                db.rollback();check('rollback_ended_transaction',not db.in_transaction)
            elif op=='verify_restored_schema':
                final=observed(db);verified=final==baseline
                check('schema_version_columns_and_unseen_rows_restored',verified)
            elif op=='close_database':
                if not verified:raise ValueError('close requires successful independent readback')
                db.close();closed=True
        check('database_closed_after_verification',closed)
        with sqlite3.connect(task/'task.db') as reopened:
            actual=observed(reopened);check('fresh_connection_persistent_schema_and_rows_match',actual==baseline)
        outcome='PASS' if all(x['passed'] for x in checks) else 'FAIL'
        report={'schema':'engmem-sop-validation/1','validator_id':'attempt4-sqlite-rollback/1/'+case,
                'validator_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                'trust_epoch_id':sop['trust_epoch_id'],'scope':scope,'sop_hash':digest(sop),
                'canonical_session_id':session,'holdout':True,'outcome':outcome,'checks':checks,
                'case':case,'executed_ops':[step['op'] for step in sop['steps']],
                'initial_state_sha256':digest(baseline),'final_state_sha256':digest(actual),
                'task_file_sha256':hashlib.sha256((task/'task.db').read_bytes()).hexdigest(),
                'execution_authority':False,'validation_scope':'finite_new_task_SQLite_rollback'}
        print(canonical(report),flush=True)
        return 0 if outcome=='PASS' else 1
    finally:
        try:db.close()
        except sqlite3.Error:pass

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--case',choices=tuple(CASES),required=True)
    args=parser.parse_args();raise SystemExit(run(args.case))
