"""Native scope revisions do not repair historical gaps or bypass cache checks."""
import copy
import hashlib
import json
import unittest

from engmem.sources.owner import OwnerExportError,OwnerSnapshotReader
from engmem.tests import test_owner_export as owner_fixtures


class OwnerScopeRevisionTests(unittest.TestCase):
    def setUp(self):
        self.f=owner_fixtures.OwnerEpochSnapshotTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.initial='b'*64
        self.receipt={**self.f.epoch,'owner':{'scope_bindings_sha256':self.initial}}
        self.f.reader=OwnerSnapshotReader(self.f.path,epoch=self.receipt)
        self.prefix=f"owner-scope/v1/{self.f.epoch['epoch_id']}/{hashlib.sha256(str(self.f.root).encode()).hexdigest()}/entry/"
        self.previous=None

    def revision(self,number=1):
        value={'schema':'opencode.owner-scope-revision/v1','memory_epoch':self.f.epoch,
            'initial_bindings_sha256':self.initial,'directory':str(self.f.root),
            'binding':{'scope':self.f.scope,'owner_project_id':'native_fixture','git':{'kind':'none'}},
            'revision':number,'previous':self.previous,'helper_manifest_sha256':'c'*64,'observed_at_ms':1}
        raw=self.f.packed(value);key=self.prefix+str(number).zfill(16)
        reference={'key':key,'sha256':hashlib.sha256(raw.encode()).hexdigest()}
        self.f.db.execute('INSERT INTO kv VALUES(?,?)',(key,raw));self.f.db.commit()
        self.f.obs['proof']={**self.f.obs['proof'],'owner_project_id':'native_fixture','scope_admission':reference}
        self.previous=reference
        return key,value

    def test_actual_readonly_sqlite_consumes_revisions_and_original_epoch_binding_remains_exact(self):
        self.revision();self.f.session();self.f.append(row=self.f.row('first'))
        first=self.f.reader.snapshot('ses_epoch')
        self.assertTrue(first['native_scope_admission_verified']);self.assertTrue(first['privacy_complete'])
        self.assertEqual(first['gaps'],[])
        self.revision(2);self.f.append(row=self.f.row('second'))
        second=self.f.reader.snapshot('ses_epoch')
        self.assertTrue(second['native_scope_admission_verified']);self.assertEqual(second['gaps'],[])
        self.assertEqual(self.f.reader.initial_bindings_sha256,self.initial)
        self.assertEqual(self.f.reader.epoch,self.f.epoch)

    def test_cached_journal_does_not_hide_tampered_or_missing_revision_bytes(self):
        key,value=self.revision();self.f.session();self.f.append(row=self.f.row('visible'))
        self.assertTrue(self.f.reader.snapshot('ses_epoch')['privacy_complete'])
        self.f.db.execute('UPDATE kv SET value=? WHERE key=?',(self.f.packed({**value,'observed_at_ms':2}),key));self.f.db.commit()
        with self.assertRaisesRegex(OwnerExportError,'scope_revision_integrity'):
            self.f.reader.snapshot('ses_epoch')
        self.f.db.execute('DELETE FROM kv WHERE key=?',(key,));self.f.db.commit()
        with self.assertRaisesRegex(OwnerExportError,'scope_revision_missing'):
            self.f.reader.snapshot('ses_epoch')

    def test_wrong_initial_binding_or_cross_scope_refused(self):
        self.revision();self.f.session()
        reader=OwnerSnapshotReader(self.f.path,epoch={**self.receipt,'owner':{'scope_bindings_sha256':'d'*64}})
        with self.assertRaisesRegex(OwnerExportError,'scope_revision_integrity'):reader.snapshot('ses_epoch')
        reader=OwnerSnapshotReader(self.f.path,epoch=self.f.epoch)
        with self.assertRaisesRegex(OwnerExportError,'scope_revision_integrity'):reader.snapshot('ses_epoch')

    def test_existing_fixed_scope_and_historical_gap_keep_original_behavior(self):
        self.f.session();original=self.f.reader.snapshot('ses_epoch')
        self.assertFalse(original['native_scope_admission_verified']);self.assertEqual(original['gaps'],[])
        self.f.obs={**self.f.obs,'status':'UNATTESTED'}
        self.f.append(row=self.f.row('historical gap'))
        self.f.obs={**self.f.obs,'status':'ATTESTED'}
        self.revision();self.f.append(row=self.f.row('valid newer'))
        later=self.f.reader.snapshot('ses_epoch')
        self.assertTrue(later['native_scope_admission_verified']);self.assertFalse(later['privacy_complete'])
        self.assertIn('owner_scope_unattested',{g['code'] for g in later['gaps']})


if __name__=='__main__':unittest.main()
