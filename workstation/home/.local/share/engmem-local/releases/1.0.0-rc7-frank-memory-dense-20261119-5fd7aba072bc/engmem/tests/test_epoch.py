"""Trust-boundary component tests, never a substitute for owner qualification."""
import copy
from pathlib import Path
import tempfile
import unittest
from engmem import epoch
from engmem.admission import evaluate, revision
from engmem.canonical import normalize, SourceContext
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.store import Store, StoreError, digest


class EpochBoundary(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.scope=resolve('component-account',self.temp.name,git=False)
        self.receipt=epoch.create(t0_unix_ms=1000,mode='QUALIFICATION',
            owner={'exe_sha256':'a'*64},memory_release={'source':'component-only'},
            privacy_policy='engmem-privacy/2',schema_version=3,
            capture_cursor_start={'event_seq':0},scope_policy={'scope':self.scope.as_dict()},
            hindsight_namespace='component-fresh',sop_generation='component-generation',
            code_provider_generation='component-code')
        self.store=Store(Path(self.temp.name)/'store.db');self.addCleanup(self.store.close)
        self.store.bind_privacy_namespace('component-fresh',2)
        self.store.bind_trusted_epoch(self.receipt)

    def record(self, *, status='TRUSTED_POST_T0', time=1001, raw_trust_only=False):
        raw={'source_record_id':'msg_component','canonical_session_id':'ses_component',
             'event_type':'user_message','content':'Bounded component statement',
             'source_revision':'1','source_hash':digest('component-owner-row')}
        proof={'epoch_id':self.receipt['epoch_id'],'source_hash':raw['source_hash'],
               'observed_at_ms':time,'journal_revision':1,'owner_event_seq':1,
               'event_id':'event_component','journal_head_sha256':'b'*64,'entry_sha256':'c'*64,
               'scope':self.scope.as_dict(),'origin_status':status}
        extra={'trust_epoch_id':self.receipt['epoch_id'],'trust_status':status,'owner_proof':proof}
        if raw_trust_only:raw.update(extra);extra={}
        return normalize(raw,SourceContext('opencode_projection',self.scope,Redactor(b'component-redaction'),extra=extra))

    def test_receipt_hash_mode_and_binding_are_immutable(self):
        for key,value in [('mode','PRODUCTION'),('t0_unix_ms',1002),('hindsight_namespace','foreign')]:
            other=copy.deepcopy(self.receipt);other[key]=value
            with self.assertRaises(ValueError):epoch.validate(other)
        self.assertEqual(self.store.trusted_epoch()['mode'],'QUALIFICATION')

    def test_legacy_and_pre_t0_records_cannot_enter_trusted_store(self):
        for record in [self.record(status=s) for s in epoch.LEGACY]+[self.record(time=999)]:
            self.assertFalse(self.store.record_trusted(record))
            with self.assertRaises(StoreError):
                with self.store.tx() as db:self.store.put_records(db,'owner-component',[record])
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],0)

    def test_raw_payload_cannot_assert_epoch_authority(self):
        record=self.record(raw_trust_only=True)
        self.assertNotIn('trust_epoch_id',record)
        self.assertFalse(self.store.record_trusted(record))

    def test_owner_scope_hash_revision_and_origin_are_required(self):
        original=self.record();self.assertTrue(self.store.record_trusted(original))
        for field,value in [('scope',{}),('source_hash','d'*64),('journal_revision',0),
                            ('entry_sha256',None),('origin_status','LEGACY_UNVERIFIED')]:
            record=copy.deepcopy(original);record['owner_proof'][field]=value
            self.assertFalse(self.store.record_trusted(record),field)

    def test_records_outbox_and_exact_admission_rollback_atomically(self):
        record=self.record()
        with self.assertRaises(RuntimeError):
            with self.store.tx() as db:
                self.store.put_records(db,'owner-component',[record])
                self.store.enqueue(db,'episodes','retain','doc-component',{'member_ids':[record['evidence_id']]})
                self.store.set_admission(db,'ses_component',self.scope.as_dict(),'revision',2,
                    'CURRENT','checked',trust_epoch_id=self.receipt['epoch_id'])
                raise RuntimeError('crash_before_commit')
        self.assertIsNone(self.store.get(record['evidence_id']))
        self.assertIsNone(self.store.admission('ses_component'))
        self.assertEqual(self.store.q('SELECT count(*) FROM deliveries')[0][0],0)

    def test_epoch_cannot_rebind_on_reopen(self):
        other=epoch.create(**{k:v for k,v in self.receipt.items() if k not in ('epoch_schema','epoch_id','receipt_sha256')})
        self.store.bind_trusted_epoch(other,verify_only=True)
        other=copy.deepcopy(self.receipt);other['epoch_id']='foreign'
        with self.assertRaises(ValueError):self.store.bind_trusted_epoch(other)

    def test_runtime_frame_revision_fences_same_projection(self):
        snap={'consistent':True,'epoch':self.receipt,'trust_state':'POST_T0',
              'scope_observation':{'status':'ATTESTED','scope':self.scope.as_dict()},'ancestors':[],'gaps':[],
              'watermark':{'event_seq':1,'journal_revision':1,'journal_head_sha256':'b'*64,
                           'projection_sha256':'c'*64,'frames_sha256':'d'*64}}
        captured={'privacy_epoch':2,'trust_epoch_id':self.receipt['epoch_id'],'state':'CURRENT',
                  'scope':self.scope.as_dict(),'owner_revision':revision(snap)}
        self.assertTrue(evaluate(snap,captured,self.scope,trusted_epoch=self.receipt)['allowed'])
        snap['watermark']['frames_sha256']='e'*64
        self.assertEqual(evaluate(snap,captured,self.scope,trusted_epoch=self.receipt)['state'],'LAGGING')

    def test_post_t0_label_cannot_clear_legacy_ancestor(self):
        snap={'consistent':True,'epoch':self.receipt,'trust_state':'LEGACY_QUARANTINED'}
        self.assertEqual(evaluate(snap,None,self.scope,trusted_epoch=self.receipt)['state'],'QUARANTINED')
        snap['epoch']={**self.receipt,'epoch_id':'foreign'}
        self.assertEqual(evaluate(snap,None,self.scope,trusted_epoch=self.receipt)['state'],'QUARANTINED')


if __name__=='__main__':unittest.main()
