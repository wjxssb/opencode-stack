"""Remote bank delivery cannot enter local legacy mode. No external calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from engmem import config, epoch
from engmem.deliver import BackendError, Deliverer
from engmem.scope import resolve
from engmem.store import Store, StoreError
from engmem.tests.test_remote_owner import identity


class RemoteDeliveryBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.cfg=config.load(self.root/'absent-config.json')
        self.cfg['hindsight'].update(service_instance_id='remote-delivery-component',privacy_epoch=2)
        self.cfg['llm_gate'].update(require_jobs=True,job_ledger_path=str(self.root/'jobs.db'),job_ledger_root=str(self.root))
        self.cfg['opencode']['remote_owner']={'identity':identity()}
        self.store=Store(self.root/'store.db');self.addCleanup(self.store.close)
        self.store.bind_privacy_namespace('remote-delivery-component',2)
        self.backend=Mock()

    def receipt(self,namespace='remote-delivery-component',t0=1):
        return epoch.create(t0_unix_ms=t0,mode='QUALIFICATION',owner={'exe_sha256':'c'*64},
            memory_release={'source':'component'},privacy_policy='engmem-privacy/2',schema_version=3,
            capture_cursor_start={'event_seq':0},scope_policy={'scope':resolve('candidate',str(self.root),git=False).as_dict()},
            hindsight_namespace=namespace,sop_generation='component',code_provider_generation='component')

    def assert_no_delivery(self):
        self.backend.assert_not_called();self.backend.request.assert_not_called()
        self.assertFalse((self.root/'jobs.db').exists())

    def test_remote_missing_qualified_epoch_cannot_prepare_legacy_retain(self):
        for remote in ({'identity':identity()},{},None):
            self.cfg['opencode']['remote_owner']=remote
            with self.assertRaisesRegex(ValueError,'qualified_epoch_required'):
                Deliverer(self.cfg,self.store,self.backend)
        self.assert_no_delivery()

    def test_configured_epoch_must_already_equal_bound_store_epoch(self):
        first=self.receipt();self.cfg['trusted_memory_epoch']=first
        with self.assertRaisesRegex(ValueError,'bound_epoch_mismatch'):
            Deliverer(self.cfg,self.store,self.backend)
        self.store.bind_trusted_epoch(first)
        self.cfg['trusted_memory_epoch']=self.receipt(t0=2)
        with self.assertRaisesRegex(ValueError,'bound_epoch_mismatch'):
            Deliverer(self.cfg,self.store,self.backend)
        self.assert_no_delivery()

    def test_cfg_other_bank_cannot_deliver_this_store(self):
        receipt=self.receipt();self.store.bind_trusted_epoch(receipt)
        self.cfg['trusted_memory_epoch']=receipt
        self.cfg['hindsight']['service_instance_id']='other-remote-bank'
        with self.assertRaisesRegex(StoreError,'privacy_namespace_identity_mismatch'):
            Deliverer(self.cfg,self.store,self.backend)
        self.assert_no_delivery()

    def test_epoch_engine_namespace_must_match_even_when_epoch_and_store_agree(self):
        receipt=self.receipt(namespace='foreign-bank');self.store.bind_trusted_epoch(receipt)
        self.cfg['trusted_memory_epoch']=receipt
        with self.assertRaisesRegex(ValueError,'epoch_namespace_mismatch'):
            Deliverer(self.cfg,self.store,self.backend)
        self.assert_no_delivery()

    def test_matching_remote_bank_still_requires_actual_owner_admission_before_retain(self):
        receipt=self.receipt();self.store.bind_trusted_epoch(receipt)
        self.cfg['trusted_memory_epoch']=receipt
        owner=identity();owner['owner_evidence_epoch']={k:receipt[k] for k in ('epoch_id','t0_unix_ms','receipt_sha256')}
        self.cfg['opencode']['remote_owner']={'identity':owner}
        registry=self.root/'registry.json'
        registry.write_text(json.dumps({'url':'http://127.0.0.1:1','password':'fixture'}));registry.chmod(0o600)
        self.cfg['opencode']['registry']=str(registry)
        delivery=Deliverer(self.cfg,self.store,self.backend)
        self.assertTrue(delivery.owner.remote);self.assertIsNotNone(delivery.jobs)
        item={'body':{'metadata':{'scope':resolve('candidate',str(self.root),git=False).as_dict(),
            'revision':'fixture','episode_id':'missing_episode'},'text':'fixture retained data','member_ids':[]},
            'lane':'episodes','document_id':'fixture','payload_hash':'fixture'}
        with self.assertRaisesRegex(BackendError,'episode_not_current'):
            delivery._item(item)
        self.backend.request.assert_not_called()


if __name__=='__main__':unittest.main()
