import copy
import tempfile
from pathlib import Path
import unittest
from engmem.admission import evaluate, revision
from engmem.scope import resolve, FIELDS
from engmem.store import Store


class Admission(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.scope=resolve('acct',self.temp.name,git=False).as_dict()
        self.store=Store(Path(self.temp.name)/'store.db');self.addCleanup(self.store.close)
        self.snapshot={'consistent':True,'scope_observation':{'status':'ATTESTED','scope':self.scope},
                       'watermark':{'event_seq':10,'journal_revision':2,'journal_head_sha256':'a'*64,
                                    'projection_sha256':'b'*64,'frames_sha256':'c'*64},'gaps':[],'ancestors':[]}
    def admitted(self):
        with self.store.tx() as db:self.store.set_admission(db,'ses_x',self.scope,revision(self.snapshot),2,'CURRENT','privacy_v2_checked')
        return self.store.admission('ses_x')
    def test_all_explicit_states_and_exact_revision(self):
        self.assertEqual(evaluate(None,None,self.scope)['state'],'UNAVAILABLE')
        self.assertEqual(evaluate(self.snapshot,None,self.scope)['state'],'LAGGING')
        captured=self.admitted();self.assertTrue(evaluate(self.snapshot,captured,self.scope)['allowed'])
        self.snapshot['watermark']['projection_sha256']='d'*64
        self.assertEqual(evaluate(self.snapshot,captured,self.scope)['state'],'LAGGING')
        self.snapshot['gaps']=['deleted_revision_missing']
        self.assertEqual(evaluate(self.snapshot,captured,self.scope)['state'],'GAP')
        self.assertEqual(evaluate(self.snapshot,captured,self.scope,1)['state'],'QUARANTINED')
    def test_every_scope_field_and_unattested_ancestor_denied(self):
        captured=self.admitted()
        for field in FIELDS:
            wanted=dict(self.scope);wanted[field]='foreign'
            self.assertFalse(evaluate(self.snapshot,captured,wanted)['allowed'],field)
        self.snapshot['ancestors']=[{'scope_observation':{'status':'UNATTESTED','scope':None}}]
        self.assertEqual(evaluate(self.snapshot,captured,self.scope)['state'],'GAP')
    def test_scope_or_epoch_mismatch_cannot_reuse_captured_proof(self):
        captured=self.admitted();captured['privacy_epoch']=1
        self.assertEqual(evaluate(self.snapshot,captured,self.scope)['state'],'QUARANTINED')
        captured=self.admitted();captured['scope']['branch']='foreign'
        self.assertEqual(evaluate(self.snapshot,captured,self.scope)['state'],'QUARANTINED')
    def test_capture_and_admission_roll_back_together(self):
        with self.assertRaises(RuntimeError):
            with self.store.tx() as db:
                self.store.set_admission(db,'ses_x',self.scope,revision(self.snapshot),2,'CURRENT','checked')
                raise RuntimeError('crash_before_commit')
        self.assertIsNone(self.store.admission('ses_x'))
    def test_namespace_identity_cannot_reopen_old_or_change_epoch(self):
        from engmem.store import StoreError
        for instance,epoch in [('engmem-prod-1',2),('fresh',1)]:
            with self.assertRaises(StoreError):self.store.bind_privacy_namespace(instance,epoch)
        self.store.bind_privacy_namespace('fresh',2)
        self.store.bind_privacy_namespace('fresh',2,verify_only=True)
        with self.assertRaises(StoreError):self.store.bind_privacy_namespace('another',2)


if __name__=='__main__':unittest.main()
