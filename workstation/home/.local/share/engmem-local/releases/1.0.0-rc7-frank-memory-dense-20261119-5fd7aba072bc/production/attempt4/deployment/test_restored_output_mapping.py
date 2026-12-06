import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest

SPEC=importlib.util.spec_from_file_location('restored_output_verifier',Path(__file__).resolve().parents[2]/'tools/verify_recovery.py')
TOOL=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(TOOL)


class RestoredOutputMappingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.original=self.root/'old-owner';self.target=self.root/'restored-output';self.target.mkdir()
        self.body=('Bounded full native output 证据\n'*4000).encode();(self.target/'output_123').write_bytes(self.body)
        self.metadata={'truncated':True,'outputPath':str(self.original/'output_123'),
            'outputReceipt':{'version':1,'sha256':TOOL.owner_module.digest_bytes(self.body),'bytes':len(self.body)}}
        self.mapping=TOOL.RestoredOwnerOutput(self.original,self.target)

    def tearDown(self):self.tmp.cleanup()

    def test_large_copied_output_verified_with_missing_original_root_no_metadata_rewrite(self):
        before=copy.deepcopy(self.metadata)
        result=self.mapping(self.metadata,output_root=self.target)
        self.assertGreater(len(self.body),100000)
        self.assertEqual(result['content_bytes'],self.body);self.assertEqual(self.metadata,before)

    def test_outside_root_traversal_noncanonical_relative_and_prefix_collision_denied(self):
        for p in [str(self.root/'elsewhere/output_123'),str(self.original)+'/../restored-output/output_123',
                  str(self.original)+'//output_123','output_123',str(self.original)+'evil/output_123']:
            with self.subTest(p=p),self.assertRaises(TOOL.owner_module.OwnerExportError):
                self.mapping({**self.metadata,'outputPath':p},output_root=self.target)

    def test_no_live_file_fallback_and_producer_sha_size_budget_verified(self):
        self.original.mkdir();(self.original/'output_123').write_bytes(self.body)
        (self.target/'output_123').write_bytes(b'tampered copy')
        with self.assertRaisesRegex(TOOL.owner_module.OwnerExportError,'mismatch'):self.mapping(self.metadata,output_root=self.target)
        (self.target/'output_123').write_bytes(self.body)
        with self.assertRaises(TOOL.owner_module.OwnerExportError):self.mapping(self.metadata,output_root=self.target,maximum=100)
        for changed in [{'sha256':'0'*64},{'bytes':len(self.body)-1},{'version':2}]:
            with self.subTest(changed=changed),self.assertRaises(TOOL.owner_module.OwnerExportError):
                self.mapping({**self.metadata,'outputReceipt':{**self.metadata['outputReceipt'],**changed}},output_root=self.target)

    def test_captured_material_receipt_does_not_promote_partial_gap(self):
        result=self.mapping(self.metadata,output_root=self.target)
        recovered={**result,'content_bytes':None,'text':result['content_bytes'].decode('utf8')}
        snapshot={'privacy_inputs':[recovered],'gaps':[],'canonical_admission_state':'GAP','canonical_reason':'tool_output_truncated_by_host'}
        receipts=TOOL.captured_output_receipts(snapshot)
        self.assertEqual(receipts,[{'sha256':self.metadata['outputReceipt']['sha256'],'bytes':len(self.body)}])
        self.assertEqual(snapshot['canonical_admission_state'],'GAP')
        recovered['text']+='extra'
        with self.assertRaisesRegex(ValueError,'material_receipt'):TOOL.captured_output_receipts(snapshot)

    def test_symlink_and_wrong_physical_root_denied_and_scoped_adapter_restored(self):
        (self.target/'output_123').unlink();outside=self.root/'outside';outside.write_bytes(self.body);(self.target/'output_123').symlink_to(outside)
        with self.assertRaises((TOOL.owner_module.OwnerExportError,OSError)):self.mapping(self.metadata,output_root=self.target)
        with self.assertRaises(TOOL.owner_module.OwnerExportError):self.mapping(self.metadata,output_root=self.root)
        original=TOOL.owner_module.full_output
        with TOOL.restored_output_mapping(self.original,self.target):self.assertIsInstance(TOOL.owner_module.full_output,TOOL.RestoredOwnerOutput)
        self.assertIs(TOOL.owner_module.full_output,original)


if __name__=='__main__':unittest.main()
