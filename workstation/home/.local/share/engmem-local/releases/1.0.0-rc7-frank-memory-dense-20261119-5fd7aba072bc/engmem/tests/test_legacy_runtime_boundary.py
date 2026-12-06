import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engmem.sources import local_runtime as L
from engmem.sources.owner import OwnerExportError


class LegacyRuntimeBoundaryTests(unittest.TestCase):
    def setup_fixture(self,root):
        def pin(name,value):
            path=root/name;path.write_text(json.dumps(value));path.chmod(0o600)
            return {'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
        guard=L.LocalRuntimeGuard.__new__(L.LocalRuntimeGuard)
        guard.epoch={'epoch_id':'legacy_original','t0_unix_ms':1,'hindsight_namespace':'ORIGINAL_BANK',
            'owner':{'pid':1,'start_ticks':10,'exe_sha256':'a'*64},'memory_release':{'manifest_sha256':'b'*64}}
        qualification={name:pin(name+'.json',{'status':status,'epoch_id':'legacy_original','artifact_manifest_sha256':'b'*64,
            'owner':guard.epoch['owner']}) for name,status in [('canary','PASS_PRODUCTION_CANARY'),('sop','PASS_PRODUCTION_SOP')]}
        store={'path':'/original/store.db','device':1,'inode':2,'trusted_epoch_sha256':'c'*64}
        baseline=pin('reader.json',{'schema':'opencode.memory.legacy-reader-baseline/v1',
            'status':'PASS_PRESERVED_ORIGINAL_RAW_READER_SEMANTICS','epoch_id':'legacy_original','namespace':'ORIGINAL_BANK',
            'memory_store':store,'affected_session_ids':['ses_actual_historical_gap']})
        boundary={'schema':'engmem.legacy-runtime-boundary/v1','kind':'FIRST_LIVE_RUNTIME_GUARD_ACTIVATION',
            'activated_at_unix_ms':2,'prior_live_owner_continuity':'NOT_PROVEN',
            'historical_reader_semantics':'PRESERVED_RAW_JOURNAL_ADMISSION','original_qualification':qualification,
            'reader_baseline':baseline,'affected_session_ids':['ses_actual_historical_gap']}
        continuation={'status':'PASS_OWNER_MIGRATION_WITH_LEGACY_BOUNDARY','legacy_boundary':boundary,'memory_store':store}
        module=root/'engmem/sources/local_runtime.py';module.parent.mkdir(parents=True);module.write_text('immutable test module')
        owner=module.with_name('owner.py');owner.write_text('immutable owner reader')
        manifest={'files':{str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest() for path in (module,owner)}}
        path=root/'MANIFEST.json';path.write_text(json.dumps(manifest))
        freeze={'memory_artifact':{'root':str(root),'manifestSha256':hashlib.sha256(path.read_bytes()).hexdigest()}}
        return guard,continuation,{'legacy_boundary':boundary},freeze,module

    def test_legacy_transition_keeps_original_history_rules_but_does_not_claim_continuous_old_owner(self):
        with tempfile.TemporaryDirectory() as temp:
            guard,continuation,proof,freeze,module=self.setup_fixture(Path(temp))
            before=guard.epoch.copy()
            with patch.object(L,'__file__',str(module)):
                guard._legacy_boundary(continuation,proof,freeze,{},['ses_original_current'])
                with self.assertRaisesRegex(OwnerExportError,'existing_history_gap'):
                    guard._legacy_boundary(continuation,proof,freeze,{},['ses_actual_historical_gap'])
            self.assertEqual(guard.epoch,before)
            continuation['legacy_boundary']['prior_live_owner_continuity']='PROVEN'
            with self.assertRaisesRegex(OwnerExportError,'legacy_boundary_invalid'):
                guard._legacy_boundary(continuation,proof,freeze,{},[])

    def test_original_canary_epoch_and_actual_receiver_source_bytes_are_mandatory(self):
        with tempfile.TemporaryDirectory() as temp:
            guard,continuation,proof,freeze,module=self.setup_fixture(Path(temp))
            with patch.object(L,'__file__',str(module)):
                module.write_text('changed receiver')
                with self.assertRaisesRegex(OwnerExportError,'memory_source_unqualified'):
                    guard._legacy_boundary(continuation,proof,freeze,{},[])
            reference=continuation['legacy_boundary']['original_qualification']['canary']
            Path(reference['path']).write_text('{}')
            with self.assertRaisesRegex(OwnerExportError,'qualification_pin_changed'):
                guard._legacy_boundary(continuation,proof,freeze,{},[])


if __name__=='__main__':unittest.main()
