"""Actual loopback HTTP/SQLite component tests; no model or production writes."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from engmem import remote_selection, remote_status
from engmem.job_budget import JobLedger, JobLimits, JobStopped
from engmem.llmgate import ModelSelection, SelectionRejected
from engmem.sources import owner as local_owner
from engmem.sources import remote_owner
from engmem.sources.opencode import OpenCodeAPI, ExportError
from engmem.sources.remote_owner import RemoteOwnerReader, identity_key, OwnerExportError
from engmem.store import Store
from engmem.coordinator import Coordinator
from engmem.privacy import Redactor
from engmem.tests import test_remote_owner as fixtures


def private(path,value):
    path.write_text(json.dumps(value));path.chmod(0o600)
    return {'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}


def registration(fixture):
    return {'schema':'opencode.ssh.owner-registration.v1','url':fixture.reader.base,
        'password':fixture.password,'pid':fixture.owner['process']['pid'],
        'owner':fixture.owner,'catalogDigest':'f'*64}


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.RemoteOwnerTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve();self.registry=self.root/'owner-service.json'
        private(self.registry,registration(self.fixture))

    def test_password_rotates_at_same_endpoint_for_owner_and_projection_clients(self):
        reader=RemoteOwnerReader.from_registry(self.registry,expected_identity=self.fixture.owner)
        api=OpenCodeAPI.from_registry(self.registry)
        reader.snapshot('ses_remote');api.get('/api/info')
        self.fixture.password='rotated-fixture-password';private(self.registry,registration(self.fixture))
        reader.snapshot('ses_remote');api.get('/api/info')
        record=registration(self.fixture);record['url']='http://127.0.0.1:1';private(self.registry,record)
        with self.assertRaisesRegex(OwnerExportError,'endpoint_changed'):reader.snapshot('ses_remote')
        with self.assertRaisesRegex(ExportError,'endpoint_changed'):api.get('/api/info')

    def test_registration_schema_and_public_file_changes_cannot_restore_legacy_fallback(self):
        reader=RemoteOwnerReader.from_registry(self.registry,expected_identity=self.fixture.owner)
        api=OpenCodeAPI.from_registry(self.registry)
        record=registration(self.fixture);record['schema']='legacy';private(self.registry,record)
        with self.assertRaisesRegex(OwnerExportError,'registration_invalid'):reader.snapshot('ses_remote')
        with self.assertRaisesRegex(ExportError,'schema_changed'):api.get('/api/info')
        private(self.registry,registration(self.fixture));self.registry.chmod(0o644)
        with self.assertRaisesRegex(OwnerExportError,'private_file'):reader.snapshot('ses_remote')
        with self.assertRaisesRegex(OwnerExportError,'private_file'):api.get('/api/info')

    def test_rotated_owner_requires_exact_operator_continuation_and_preservation_proof(self):
        previous=copy.deepcopy(self.fixture.owner)
        reader=RemoteOwnerReader.from_registry(self.registry,expected_identity=previous)
        current=copy.deepcopy(previous);current['process']['pid']+=1
        current['process']['proc_start']='100';current['epoch']['id']='ownerepoch_'+'d'*64
        self.fixture.owner=current;private(self.registry,registration(self.fixture))
        with self.assertRaisesRegex(OwnerExportError,'requalification_required'):reader.snapshot('ses_remote')
        proof={'schema':'engmem.remote-owner-continuation-qualification/v1',
            'status':'PASS_ACTUAL_REMOTE_OWNER_CONTINUATION','origin':None,
            'previous_identity':identity_key(previous),'current_identity':identity_key(current),
            'preservation':{'journal_before':{'count':0,'sha256':'e'*64},'journal_after':{'count':0,'sha256':'e'*64}}}
        proof_ref=private(self.root/'proof.json',proof)
        required=[Path(local_owner.__file__).resolve(),Path(remote_owner.__file__).resolve()]
        freeze_ref=private(self.root/'freeze.json',{'schema':'engmem.remote-reader-source-freeze/v1',
            'sources':{str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in required}})
        continuation=self.root/'continuation.json'
        receipt={'schema':'engineering-memory-owner-continuation/v3','status':'PASS_REMOTE_OWNER_CONTINUATION',
            'stable_owner_id':previous['owner_id'],'origin':None,'previous_owner':previous,'current_owner':current,
            'qualification':{'recovery_owner':proof_ref,'source_freeze':freeze_ref}}
        private(continuation,receipt);reader.continuation=str(continuation)
        reader.snapshot('ses_remote');self.assertEqual(reader.expected,identity_key(current))
        current['database']['ino']='999';self.fixture.owner=current;private(self.registry,registration(self.fixture))
        with self.assertRaisesRegex(OwnerExportError,'continuation_binding'):reader.snapshot('ses_remote')

    def test_fresh_reader_replays_two_operator_bound_restart_hops_atomically(self):
        initial=copy.deepcopy(self.fixture.owner)
        owners=[initial]
        for index in (1,2):
            value=copy.deepcopy(initial);value['process']['pid']+=index
            value['process']['proc_start']=str(100+index);value['epoch']['id']='ownerepoch_'+str(index)*64
            owners.append(value)
        required=[Path(local_owner.__file__).resolve(),Path(remote_owner.__file__).resolve()]
        freeze=private(self.root/'freeze.json',{'schema':'engmem.remote-reader-source-freeze/v1',
            'sources':{str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in required}})
        receipts=[]
        for index in (1,2):
            proof=private(self.root/f'proof-{index}.json',{'schema':'engmem.remote-owner-continuation-qualification/v1',
                'status':'PASS_ACTUAL_REMOTE_OWNER_CONTINUATION','kind':'COMPONENT_FIXTURE_ONLY','origin':None,
                'previous_identity':identity_key(owners[index-1]),'current_identity':identity_key(owners[index]),
                'preservation':{'journal_before':{'count':index,'sha256':'e'*64},'journal_after':{'count':index,'sha256':'e'*64}}})
            receipt={'schema':'engineering-memory-owner-continuation/v3','status':'PASS_REMOTE_OWNER_CONTINUATION',
                'stable_owner_id':initial['owner_id'],'origin':None,'previous_owner':owners[index-1],
                'current_owner':owners[index],'qualification':{'source_freeze':freeze,'recovery_owner':proof}}
            if receipts:receipt['previous']=receipts[-1]
            receipts.append(private(self.root/f'continuation-{index}.json',receipt))
        self.fixture.owner=owners[2];private(self.registry,registration(self.fixture))
        reader=RemoteOwnerReader.from_registry(self.registry,expected_identity=initial,
            continuation=receipts[-1]['path'])
        reader.snapshot('ses_remote');self.assertEqual(reader.expected,identity_key(owners[2]))
        broken=json.loads(Path(receipts[0]['path']).read_text());broken['current_owner']=initial
        # Even rehashed history cannot skip a mismatched intermediate owner.
        private(Path(receipts[0]['path']),broken)
        latest=json.loads(Path(receipts[-1]['path']).read_text())
        latest['previous']['sha256']=hashlib.sha256(Path(receipts[0]['path']).read_bytes()).hexdigest()
        private(Path(receipts[-1]['path']),latest)
        direct=RemoteOwnerReader(self.fixture.reader.base,self.fixture.password,expected_identity=initial)
        direct.registry=str(self.registry);direct.continuation=receipts[-1]['path']
        with self.assertRaisesRegex(OwnerExportError,'continuation_binding'):direct.snapshot('ses_remote')
        self.assertEqual(direct.expected,identity_key(initial))


class BankControlTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.RemoteOwnerEpochTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        original=self.fixture.coordinator();self.cfg=original.cfg
        self.bank=self.fixture.source.root/'bank';(self.bank/'state').mkdir(parents=True)
        store=Store(self.bank/'state/store.db');self.addCleanup(store.close)
        store.bind_privacy_namespace(self.cfg['hindsight']['service_instance_id'],2)
        self.co=Coordinator(self.cfg,store,self.fixture.remote,Redactor(b'r'*32))
        self.fixture.admit_episode(self.co)
        self.registry=self.bank/'state/owner-service.json'
        private(self.registry,{'schema':'opencode.ssh.owner-registration.v1',
            'url':self.fixture.remote.base,'password':'fixture','pid':self.fixture.owner['process']['pid'],
            'owner':self.fixture.owner,'catalogDigest':'f'*64})
        private(self.bank/'bank.json',{'schema':'opencode.memory.bank.v1','ownerID':self.fixture.owner['owner_id']})
        self.controls=self.bank/'controls.json';self.status=self.bank/'state/model-selection.json'
        private(self.controls,{'ownerID':self.fixture.owner['owner_id'],'model':'fixture/model#high'})
        self.cfg['opencode']['registry']=str(self.registry)
        proof=self.bank/'qualification.json'
        private(proof,{'schema':'engmem.remote-memory-qualification/v1',
            'status':'PASS_ACTUAL_REMOTE_MEMORY_PIPELINE','owner_id':self.fixture.owner['owner_id'],
            'memory_epoch_id':self.co.epoch['epoch_id'],'memory_receipt_sha256':self.co.epoch['receipt_sha256'],
            'memory_source_sha256':remote_status.source_digest()})
        self.cfg['opencode']['remote_owner']={'identity':self.fixture.owner,'qualification':str(proof)}
        self.cfg['llm_gate']['model_selection']={'controls':str(self.controls),'status':str(self.status)}
        choice={'backend':'https://fixture.invalid/v1','model':'fixture-model','tokenizer':{},
            'default_variant':'low','variants':{'low':{},'high':{}}}
        self.cfg['llm_gate']['selection']={'default':'fixture/model#low','choices':{'fixture/model':choice}}
        self.selection=ModelSelection({'controls':str(self.bank/'local-controls.json'),
            'status':str(self.bank/'local-status.json'),**self.cfg['llm_gate']['selection']},
            {'fixture/model':'fixture-credential'})
        private(self.selection.controls,{'model':'fixture/model#low'})

    def document(self):
        ep=self.co.store.q('SELECT episode_id FROM episodes')[0][0]
        return {'body':{'metadata':{'episode_id':ep,'scope':self.fixture.source.scope}}}

    def test_remote_pick_is_immutable_per_job_and_never_changes_local_controls_or_status(self):
        binding=remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document())
        ledger=JobLedger(self.bank/'jobs.db',allowed_root=self.bank)
        limits=JobLimits(1,1,1000,100,time.time()+30)
        ledger.create('fixture-job','fixture-bank','episodes',limits,'a'*64,remote_selection=binding)
        private(self.controls,{'ownerID':self.fixture.owner['owner_id'],'model':'fixture/model#low'})
        reused=remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document(),existing_binding=binding)
        self.assertEqual(reused,binding)
        with self.assertRaisesRegex(ValueError,'existing_job_binding_changed'):
            remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document(),
                existing_binding={**binding,'registry':str(self.bank/'other.json')})
        bound=remote_selection.for_job(self.selection,ledger,'fixture-job')
        self.assertEqual(bound.current()['ref'],'fixture/model#high')
        self.assertEqual(bound.for_payload({'model':'fixture-model'})['ref'],'fixture/model#high')
        with self.assertRaisesRegex(SelectionRejected,'payload_model_changed'):bound.for_payload({'model':'other'})
        bound.report(bound.current());self.assertFalse(self.selection.status.exists())
        self.assertEqual(json.loads(self.selection.controls.read_text())['model'],'fixture/model#low')
        with self.assertRaisesRegex(ValueError,'immutable_job_spec_collision'):
            ledger.create('fixture-job','fixture-bank','episodes',limits,'a'*64,remote_selection={**binding,'model_ref':'fixture/model#low'})
        ledger.cancel('fixture-job')
        with self.assertRaises(JobStopped):remote_selection.for_job(self.selection,ledger,'fixture-job')

    def test_wrong_bank_and_fresh_remote_scope_change_reject_before_model_resolution(self):
        binding=remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document())
        private(self.bank/'bank.json',{'schema':'opencode.memory.bank.v1','ownerID':'owner_'+'d'*64})
        with self.assertRaisesRegex(SelectionRejected,'bank_owner_mismatch'):remote_selection.BoundSelection(self.selection,binding)
        private(self.bank/'bank.json',{'schema':'opencode.memory.bank.v1','ownerID':self.fixture.owner['owner_id']});self.fixture.scope_current=False
        with self.assertRaisesRegex(SelectionRejected,'owner_not_current'):remote_selection.BoundSelection(self.selection,binding)

    def test_stable_infrastructure_registry_survives_ui_transport_close(self):
        stable=self.registry.with_name('infrastructure-owner-service.json')
        private(stable,json.loads(self.registry.read_text()))
        self.cfg['opencode']['registry']=str(stable)
        binding=remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document())
        # The UI may overwrite its independent registration with an endpoint
        # that has closed. It cannot change the worker's immutable job locator.
        transport=json.loads(self.registry.read_text());transport['url']='http://127.0.0.1:1'
        private(self.registry,transport)
        original=copy.deepcopy(binding)
        bound=remote_selection.BoundSelection(self.selection,binding)
        self.assertEqual(bound.current()['ref'],'fixture/model#high')
        self.assertEqual(binding,original)
        self.assertEqual(bound.reader.registry,str(stable))
        # The job reader verifies dynamically admitted scopes (e.g. remote-host directories) against
        # the bank's complete receipt, exactly as capture does; the trimmed binding epoch lacks it.
        epoch=Store(self.bank/'state/store.db',readonly=True).trusted_epoch()
        self.assertEqual(bound.reader.initial_bindings_sha256,(epoch.get('owner') or {}).get('scope_bindings_sha256'))
        self.assertEqual(json.loads(self.selection.controls.read_text())['model'],'fixture/model#low')

    def test_registry_allowlist_and_actual_owner_identity_are_independent_fences(self):
        binding=remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document())
        forbidden=self.registry.with_name('arbitrary-owner-service.json')
        private(forbidden,json.loads(self.registry.read_text()))
        with self.assertRaisesRegex(SelectionRejected,'bank_registry_required'):
            remote_selection.BoundSelection(self.selection,{**binding,'registry':str(forbidden)})
        for mutate in (
            lambda owner: owner['database'].__setitem__('ino','999'),
            lambda owner: owner['process'].__setitem__('host','elsewhere'),
        ):
            previous=copy.deepcopy(self.fixture.owner);mutate(self.fixture.owner)
            with self.assertRaisesRegex(OwnerExportError,'identity_changed'):
                remote_selection.BoundSelection(self.selection,binding)
            self.fixture.owner.clear();self.fixture.owner.update(previous)
        # A restart of the same armed owner (new process and binary, same DB and
        # memory epoch) is followed rather than requalified.
        for mutate in (
            lambda owner: owner['process'].__setitem__('pid',owner['process']['pid']+1),
            lambda owner: owner['process']['executable'].__setitem__('sha256','0'*64),
        ):
            previous=copy.deepcopy(self.fixture.owner);mutate(self.fixture.owner)
            bound=remote_selection.BoundSelection(self.selection,binding)
            self.assertEqual(bound.reader.expected['pid'],self.fixture.owner['process']['pid'])
            self.fixture.owner.clear();self.fixture.owner.update(previous)

    def test_store_epoch_privacy_and_symlink_are_not_bypassed_by_stable_filename(self):
        stable=self.registry.with_name('infrastructure-owner-service.json')
        private(stable,json.loads(self.registry.read_text()));self.cfg['opencode']['registry']=str(stable)
        binding=remote_selection.bind_delivery(self.cfg,self.co.store,self.fixture.remote,self.document())
        # The bank's own trusted epoch is checked before any owner is contacted.
        with self.assertRaisesRegex(SelectionRejected,'remote_selection_epoch_mismatch'):
            remote_selection.BoundSelection(self.selection,{**binding,'epoch':{**binding['epoch'],'epoch_id':'changed'}})
        path=self.bank/'state/store.db';original=path.with_name('original.db')
        path.rename(original);path.symlink_to(original)
        with self.assertRaisesRegex(SelectionRejected,'database_path_changed'):
            remote_selection.BoundSelection(self.selection,binding)

    def test_status_heartbeat_requires_actual_owner_gate_and_exact_source_qualification(self):
        healthy={'budget_remaining':100,'sample':{'ready':True}}
        body=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=1000,gate_status=healthy)
        self.assertEqual((body['availability'],body['observedAtUnixMs'],body['expiresAtUnixMs']),('AVAILABLE',1000,61000))
        self.assertEqual(body['ownerEpoch'],self.fixture.owner['epoch']['id'])
        self.assertEqual(self.status.stat().st_mode&0o777,0o600)
        self.fixture.owner['process']['pid']+=1
        self.fixture.owner['epoch']['id']='ownerepoch_'+'9'*64
        followed=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status=healthy)
        self.assertEqual((followed['availability'],followed['ownerEpoch']),('AVAILABLE','ownerepoch_'+'9'*64))
        self.fixture.owner['database']['ino']='999'
        denied=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status=healthy)
        self.assertEqual(denied['availability'],'NOT_PROVEN');self.assertEqual(denied['selectable'],{})
        denied=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status={'budget_remaining':0,'sample':{'ready':True}})
        self.assertEqual(denied['availability'],'NOT_PROVEN')
        with patch('engmem.remote_status.source_digest',return_value='0'*64):
            denied=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status=healthy)
        self.assertEqual(denied['availability'],'NOT_PROVEN')

    def test_code_response_is_checked_by_real_reader_and_fresh_remote_scope(self):
        from engmem.code.remote import RemoteCodeProvider
        scope=self.fixture.source.scope;directory=str(self.fixture.source.root)
        self.fixture.code_response={'schema':'opencode-owner-code/v1','owner':self.fixture.owner,
            'session_id':'ses_epoch','directory':directory,'scope':scope,'helper_digest':'d'*64,
            'rows':[[{'freshness':'current','scope':scope,'source_ids':['source_fixture']},
                [{'id':'source_fixture',**scope}]]]}
        provider=RemoteCodeProvider(self.cfg,self.fixture.remote)
        rows=provider.context(directory,'generateID definition',scope=scope,session_id='ses_epoch',budget_s=1)
        self.assertEqual(rows[0][0]['owner_id'],self.fixture.owner['owner_id'])
        self.assertEqual(rows[0][0]['source_ids'],[rows[0][1][0]['id']])
        self.assertEqual(provider.status()['last']['state'],'CURRENT')
        self.fixture.scope_current=False
        rows=provider.context(directory,'generateID definition',scope=scope,session_id='ses_epoch',budget_s=1)
        self.assertEqual(rows[0][0]['status'],'unavailable')
        self.assertEqual(provider.status()['last']['state'],'UNAVAILABLE')
