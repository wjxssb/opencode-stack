import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC=importlib.util.spec_from_file_location('independent_local_restore',Path(__file__).resolve().parents[2]/'tools/verify_recovery.py')
TOOL=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(TOOL)


class IndependentRestoreBindings(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.bundle=self.root/'bundle';self.bundle.mkdir()
        (self.bundle/'artifacts').mkdir()
        (self.bundle/'artifacts/bun').write_bytes(b'opaque qualified executable fixture')
        (self.bundle/'artifacts/owner-helper.js').write_bytes(b'opaque qualified helper fixture')
        self.epoch=TOOL.E.create(t0_unix_ms=100,mode='PRODUCTION',owner={'sha256':'x'},memory_release={'sha256':'y'},
            privacy_policy='privacy/qualified',schema_version='schema/qualified',capture_cursor_start={'cursor':0},
            scope_policy={'scope':'production'},hindsight_namespace='engmem-prod-a',sop_generation='engmem-prod-a',code_provider_generation='qualified')
        (self.bundle/'epoch.json').write_text(json.dumps(self.epoch))
        acp={'executable':'/missing/original/bun','helper':'/missing/original/helper.js',
             'executable_sha256':TOOL.module.sha(self.bundle/'artifacts/bun'),
             'helper_sha256':TOOL.module.sha(self.bundle/'artifacts/owner-helper.js')}
        self.cfg={'trusted_memory_epoch':'/missing/original/epoch.json','opencode':{'owner_export':{'acp':acp}}}
        self.receipt={'epoch_id':self.epoch['epoch_id'],'epoch_receipt_sha256':self.epoch['receipt_sha256'],
            'components':{'artifact:bun':{'sha256':acp['executable_sha256']},'artifact:owner-helper.js':{'sha256':acp['helper_sha256']}}}

    def tearDown(self):self.tmp.cleanup()

    def test_missing_original_paths_do_not_prevent_independent_bundle_bindings(self):
        epoch,acp,artifacts=TOOL.bundled_bindings(self.bundle,self.cfg,self.receipt)
        target=self.root/'restore';target.mkdir()
        paths=TOOL.restore_owner_artifacts(target,artifacts)
        reader=TOOL.ACPReader(paths['bun'],paths['owner-helper.js'],target/'owner_acp',
            helper_sha256=acp['helper_sha256'],executable_sha256=acp['executable_sha256'])
        reader._artifacts()
        self.assertEqual(epoch,self.epoch)
        self.assertEqual(Path(reader.executable),target/'artifacts/bun')
        self.assertEqual((paths['bun'].stat().st_mode&0o777),0o500)

    def test_inline_configuration_must_match_exact_epoch(self):
        self.cfg['trusted_memory_epoch']=copy.deepcopy(self.epoch)
        TOOL.bundled_bindings(self.bundle,self.cfg,self.receipt)
        other=TOOL.E.create(**{k:self.epoch[k] for k in TOOL.E.FIELDS if k!='epoch_schema'}|{'t0_unix_ms':101})
        self.cfg['trusted_memory_epoch']=other
        with self.assertRaisesRegex(ValueError,'inline_epoch'):TOOL.bundled_bindings(self.bundle,self.cfg,self.receipt)

    def test_receipt_hash_and_bundled_artifact_tampering_rejected(self):
        receipt=copy.deepcopy(self.receipt);receipt['epoch_receipt_sha256']='0'*64
        with self.assertRaisesRegex(ValueError,'epoch_binding'):TOOL.bundled_bindings(self.bundle,self.cfg,receipt)
        (self.bundle/'artifacts/owner-helper.js').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError,'artifact_binding'):TOOL.bundled_bindings(self.bundle,self.cfg,self.receipt)

    def test_missing_bundle_artifacts_cannot_fall_back_to_original_helper(self):
        (self.bundle/'artifacts/bun').unlink()
        with self.assertRaisesRegex(ValueError,'ordinary_owned_file'):TOOL.bundled_bindings(self.bundle,self.cfg,self.receipt)


if __name__=='__main__':unittest.main()
