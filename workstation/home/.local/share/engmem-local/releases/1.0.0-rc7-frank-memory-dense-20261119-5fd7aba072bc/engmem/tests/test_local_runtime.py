"""Real owned process and SQLite FD guard fixtures; no native qualification claim."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from engmem.sources.local_runtime import LocalRuntimeGuard
from engmem.sources.owner import OwnerExportError,OwnerSnapshotReader


def private(path,value):
    path.write_text(json.dumps(value));path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LocalRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name).resolve();self.database=self.root/'native.db'
        with sqlite3.connect(self.database) as db:db.execute('CREATE TABLE fixture(value TEXT)')
        self.epoch_path=self.root/'epoch.json';self.bindings=self.root/'bindings.json';self.validators=self.root/'validators.json'
        private(self.epoch_path,{})
        bindings_sha=private(self.bindings,{})
        validators_sha=private(self.validators,{'version':1,'commands':{}})
        self.env={'OPENCODE_OWNER_EVIDENCE':'1','OPENCODE_OWNER_EVIDENCE_EPOCH':str(self.epoch_path),
            'OPENCODE_OWNER_EVIDENCE_BINDINGS':str(self.bindings),'OPENCODE_OWNER_EVIDENCE_VALIDATORS':str(self.validators)}
        self.registry=self.root/'service.json';self.policy=self.root/'owner-environment.json'
        self.child=self.start(self.env)
        st=self.database.stat();proc=Path('/proc')/str(self.child.pid)
        self.owner={'pid':self.child.pid,'start_ticks':int((proc/'stat').read_text().rsplit(')',1)[1].split()[19]),
            'exe_sha256':hashlib.sha256((proc/'exe').read_bytes()).hexdigest(),'native_database':str(self.database),
            'native_database_device':st.st_dev,'native_database_inode':st.st_ino,'service_generation':'fixture-owned-process',
            'operator_binding_sha256':validators_sha,'scope_bindings_sha256':bindings_sha}
        self.epoch={'epoch_id':'fixture_guard','t0_unix_ms':1,'receipt_sha256':'a'*64,'owner':self.owner}
        epoch_sha=private(self.epoch_path,self.epoch)
        private(self.policy,{'schema':'opencode.owner-environment/v1','database':str(self.database),
            'environment':self.env,'files':{str(self.epoch_path):epoch_sha,str(self.bindings):bindings_sha,str(self.validators):validators_sha}})
        private(self.registry,{'pid':self.child.pid,'id':'fixture-owned-process'})
        self.cfg={'state_dir':str(self.root),'opencode':{'registry':str(self.registry),'db':str(self.database),
            'owner_export':{'runtime_guard':{'policy':str(self.policy)}}}}
        self.guard=LocalRuntimeGuard(self.cfg,self.epoch)

    def start(self,values):
        child=subprocess.Popen([sys.executable,'-B','-c',
            'import sqlite3,sys,time;db=sqlite3.connect(sys.argv[1]);print("ready",flush=True);time.sleep(120)',str(self.database)],
            env={**os.environ,**values},stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        self.assertEqual(child.stdout.readline().strip(),'ready')
        def stop():
            if child.poll() is None:child.terminate();child.wait(timeout=5)
            child.stdout.close()
        self.addCleanup(stop);return child

    def test_actual_process_environment_and_database_fd_must_match_origin(self):
        self.guard.check(['ses_fixture'])
        self.assertEqual(len(self.guard._exe_cache),1)
        self.guard.check(['ses_fixture'])
        other=self.start({})
        private(self.registry,{'pid':other.pid,'id':'fixture-owned-process'})
        with self.assertRaisesRegex(OwnerExportError,'not_armed'):self.guard.check(['ses_fixture'])

    def test_changed_epoch_file_and_armed_but_unqualified_new_process_are_refused(self):
        private(self.epoch_path,{**self.epoch,'t0_unix_ms':2})
        with self.assertRaisesRegex(OwnerExportError,'input_changed'):self.guard.check(['ses_fixture'])
        private(self.epoch_path,self.epoch)
        other=self.start(self.env);private(self.registry,{'pid':other.pid,'id':'fixture-owned-process'})
        with self.assertRaisesRegex(OwnerExportError,'current_owner_unqualified'):self.guard.check(['ses_fixture'])

    def test_snapshot_checks_guard_before_reading_or_serving_historical_rows(self):
        reader=OwnerSnapshotReader(self.database,epoch=self.epoch,runtime_guard=self.guard)
        other=self.start({});private(self.registry,{'pid':other.pid,'id':'fixture-owned-process'})
        with self.assertRaisesRegex(OwnerExportError,'not_armed'):reader.snapshot('ses_fixture')

    def test_exact_recovery_fixture_keeps_origin_and_rejects_gap_sessions(self):
        child=self.start(self.env)
        private(self.registry,{'pid':child.pid,'id':'fixture-owned-process'})
        current=self.guard._process({'pid':child.pid,'id':'fixture-owned-process'})
        origin={'path':str(self.epoch_path),'file_sha256':hashlib.sha256(self.epoch_path.read_bytes()).hexdigest(),
            **{key:self.epoch[key] for key in ('epoch_id','t0_unix_ms','receipt_sha256')}}
        def pin(path,value):
            return {'path':str(path),'sha256':private(path,value)}
        previous=pin(self.root/'previous.json',{'schema':'engineering-memory-owner-continuation/v2',
            'status':'PASS_OWNER_CONTINUATION','origin':origin,'current_owner':self.owner})
        raw=json.dumps(self.epoch,sort_keys=True,separators=(',',':'))
        store=self.root/'store.db'
        with sqlite3.connect(store) as db:
            db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)')
            db.execute('INSERT INTO meta VALUES(?,?)',('trusted_epoch',raw))
        st=store.stat()
        unarmed={**self.owner,'pid':self.owner['pid']+500}
        audit_value={'schema':'engmem.unarmed-observer-gap-audit/v1','status':'GAP_UNOBSERVED_WINDOW',
            'kind':'COMPONENT_FIXTURE_ONLY','observed_unarmed_owner':unarmed,
            'epoch':{key:self.epoch[key] for key in ('epoch_id','t0_unix_ms','receipt_sha256')},
            'gap':{'from_unix_ms':1,'until_unix_ms':2,'coverage':'NOT_PROVEN','affected_session_ids':['ses_missing']}}
        audit=pin(self.root/'gap-audit.json',audit_value)
        gap={'from_unix_ms':1,'until_unix_ms':2,'unarmed_owner':unarmed,
            'affected_session_ids':['ses_missing'],'coverage':'NOT_PROVEN','audit':audit}
        preserved={'evidence_count_before':0,'evidence_count_after':0}
        for prefix in ('evidence','native_journal_heads'):
            preserved[prefix+'_before_sha256']='e'*64;preserved[prefix+'_after_sha256']='e'*64
        freeze=pin(self.root/'source-freeze.json',{'status':'PASS_QUALIFIED_NOT_ACTIVATED',
            'binary_sha256':current['exe_sha256'],'kind':'COMPONENT_FIXTURE_ONLY'})
        proof_value={'status':'PASS_OWNER_RECOVERY_WITH_GAP','new_owner':current,
            'old_owner':self.owner,'observed_unarmed_owner':unarmed,'epoch_file_sha256':origin['file_sha256'],
            'preservation':preserved,'gap':gap,'source_freeze_sha256':freeze['sha256']}
        proof=pin(self.root/'proof.json',proof_value)
        continuation=self.root/'continuation.json'
        body={'schema':'engineering-memory-owner-continuation/v4','status':'PASS_OWNER_CONTINUATION_WITH_GAP',
            'origin':origin,'previous':previous,'previous_owner':self.owner,'current_owner':current,
            'observed_unarmed_owner':unarmed,'preservation':preserved,'gap':gap,
            'memory_store':{'path':str(store),'device':st.st_dev,'inode':st.st_ino,
                'trusted_epoch_sha256':hashlib.sha256(raw.encode()).hexdigest()},
            'qualification':{'recovery_owner':proof,'source_freeze':freeze}}
        private(continuation,body);self.guard.guard['continuation']=str(continuation)
        self.guard.check(['ses_preserved'])
        with self.assertRaisesRegex(OwnerExportError,'unobserved_session_gap'):self.guard.check(['ses_missing'])
        original=copy.deepcopy(body)
        observed={'schema':'engmem.observed-owner/v1','status':'OBSERVED_ARMED_UNQUALIFIED_OWNER',
            'owner':{**current,'pid':current['pid']+1000},'observer_armed':True,'coverage':'NOT_PROVEN',
            'epoch':audit_value['epoch']}
        intermediate={'owner':observed['owner'],'observer_armed':True,
            'evidence':pin(self.root/'intermediate.json',observed)}
        entries=[intermediate]
        audit_value_with_intermediate={**audit_value,'observed_intermediate_owners':entries}
        body=copy.deepcopy(original);body['observed_intermediate_owners']=entries
        body['gap']['audit']=pin(self.root/'gap-audit.json',audit_value_with_intermediate)
        proof_with_intermediate={**proof_value,'observed_intermediate_owners':entries,
            'handoff_owner':observed['owner'],'gap':body['gap']}
        body['qualification']['recovery_owner']=pin(self.root/'proof.json',proof_with_intermediate)
        private(continuation,body);self.guard.check(['ses_preserved'])
        # Even correctly pinned observed process evidence cannot grant coverage.
        pin(self.root/'intermediate.json',{**observed,'coverage':'COMPLETE'})
        with self.assertRaisesRegex(OwnerExportError,'qualification_pin_changed'):self.guard.check(['ses_preserved'])
        pin(self.root/'intermediate.json',observed)
        body['qualification']['recovery_owner']=pin(self.root/'proof.json',
            {**proof_with_intermediate,'handoff_owner':unarmed})
        private(continuation,body)
        with self.assertRaisesRegex(OwnerExportError,'intermediate_binding_invalid'):self.guard.check(['ses_preserved'])
        private(continuation,original)
        # A correctly hashed audit still cannot claim different bounds or coverage.
        for changed in ({**audit_value,'gap':{**audit_value['gap'],'until_unix_ms':3}},
                {**audit_value,'gap':{**audit_value['gap'],'coverage':'COMPLETE'}},
                {**audit_value,'observed_unarmed_owner':current}):
            body=copy.deepcopy(original)
            body['gap']['audit']=pin(self.root/'gap-audit.json',changed)
            value={**proof_value,'gap':body['gap']}
            body['qualification']['recovery_owner']=pin(self.root/'proof.json',value)
            private(continuation,body)
            with self.assertRaisesRegex(OwnerExportError,'gap_audit_invalid'):self.guard.check(['ses_preserved'])
        pin(self.root/'gap-audit.json',audit_value)
        body=copy.deepcopy(original)
        body['qualification']['recovery_owner']=pin(self.root/'proof.json',{**proof_value,'source_freeze_sha256':'f'*64})
        private(continuation,body)
        with self.assertRaisesRegex(OwnerExportError,'recovery_unqualified'):self.guard.check(['ses_preserved'])
        body=copy.deepcopy(original);pin(self.root/'proof.json',proof_value)
        body['previous_owner']=unarmed;private(continuation,body)
        with self.assertRaisesRegex(OwnerExportError,'gap_binding_invalid'):self.guard.check(['ses_preserved'])
