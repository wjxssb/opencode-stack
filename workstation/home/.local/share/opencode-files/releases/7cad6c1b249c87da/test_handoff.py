import json
import os
import subprocess
import select
import signal
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import files
import handoff

class HandoffTests(unittest.TestCase):
    def test_collect_reads_registry_bounded_for_settled_files(self):
        from control import Controller
        for i in range(12): (self.a/'evidence'/f'fixture-{i}.txt').write_text(str(i))
        self.publish(self.a)
        c=Controller(self.root)
        with patch.object(c,'read',wraps=c.read) as read:
            c.collect_package(self.a,refresh=True)
        self.assertLessEqual(read.call_count,3,'settled files must not each replay the ledger')

    def test_collect_refuses_concurrent_registry_changes(self):
        from control import Controller, Conflict
        self.publish(self.a)
        c=Controller(self.root); other=Controller(self.root)
        extra=self.a/'tmp/concurrent.txt';extra.write_text('concurrent fixture')
        proof=self.a/'evidence/proof.txt';proof.write_text('changed')
        original=next(r for r in c.read()['artifacts'].values() if r['canonical_path']==str(proof))
        snapshot=c.snapshot;injected=False
        def concurrent(path,*args,**kwargs):
            nonlocal injected
            if path==proof and not injected:
                injected=True;other.register(str(extra),category='artifact')
            return snapshot(path,*args,**kwargs)
        with patch.object(c,'snapshot',side_effect=concurrent):
            with self.assertRaises(Conflict):c.collect_package(self.a,refresh=True)
        self.assertTrue(injected)
        after=c.read()['artifacts'][original['artifact_id']]
        self.assertEqual(after['revision'],original['revision'],'known concurrent change must be rejected before accepting drift')

    def test_collect_checks_registry_under_the_mutation_lock(self):
        from control import Controller, Conflict
        self.publish(self.a)
        c=Controller(self.root);other=Controller(self.root)
        candidate=self.a/'evidence/new.txt';candidate.write_text('candidate')
        concurrent=self.a/'tmp/concurrent.txt';concurrent.write_text('other')
        register=c.register;injected=False
        def race(path,*args,**kwargs):
            nonlocal injected
            if path==str(candidate) and not injected:
                injected=True;other.register(str(concurrent),category='artifact')
            return register(path,*args,**kwargs)
        with patch.object(c,'register',side_effect=race):
            with self.assertRaises(Conflict):c.collect_package(self.a,refresh=True)
        self.assertTrue(injected)
        rows=c.read()['artifacts'].values()
        self.assertFalse(any(r['canonical_path']==str(candidate) for r in rows),
                         'a concurrent registration must be detected before adopting the candidate')

    def test_collect_new_files_do_not_trigger_extra_unlocked_replays(self):
        from control import Controller
        self.publish(self.a)
        for i in range(2):(self.a/'evidence'/f'new-{i}.txt').write_text(str(i))
        c=Controller(self.root)
        with patch.object(c,'read',wraps=c.read) as read:c.collect_package(self.a,refresh=True)
        self.assertLessEqual(read.call_count,3)

    def test_unrelated_package_registry_change_does_not_abort_collection(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root);other=Controller(self.root)
        candidate=self.a/'evidence/new.txt';candidate.write_text('candidate')
        concurrent=self.b/'tmp/other.txt';concurrent.write_text('other')
        register=c.register;injected=False
        def race(path,*args,**kwargs):
            nonlocal injected
            if path==str(candidate) and not injected:
                injected=True;other.register(str(concurrent),category='artifact')
            return register(path,*args,**kwargs)
        with patch.object(c,'register',side_effect=race):c.collect_package(self.a,refresh=True)
        self.assertTrue(injected)
        self.assertTrue(any(r['canonical_path']==str(candidate) for r in c.read()['artifacts'].values()))

    def test_disappearing_file_is_reported_as_conflict(self):
        from control import Controller, Conflict
        self.publish(self.a);c=Controller(self.root);proof=self.a/'evidence/proof.txt'
        before=next(r for r in c.read()['artifacts'].values() if r['canonical_path']==str(proof))
        snapshot=c.snapshot
        def vanished(path,*args,**kwargs):
            return None if path==proof else snapshot(path,*args,**kwargs)
        with patch.object(c,'snapshot',side_effect=vanished):
            with self.assertRaises(Conflict):c.collect_package(self.a,refresh=True)
        self.assertEqual(c.read()['artifacts'][before['artifact_id']]['revision'],before['revision'])

    def test_deleted_registered_evidence_cannot_disappear_from_fresh_handoff(self):
        from control import Conflict
        self.publish(self.a);proof=self.a/'evidence/proof.txt'
        with proof.open('rb'):
            proof.unlink()
            with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')

    def test_special_file_replacement_yields_stale_and_doctor_report(self):
        from control import Controller
        self.publish(self.a);proof=self.a/'evidence/proof.txt';proof.unlink();os.mkfifo(proof)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')
        doctor=Controller(self.root).doctor()
        self.assertEqual(doctor['status'],'FAIL')
        self.assertIn('HANDOFF_STALE',{i['code'] for i in doctor['issues']})

    def test_fifo_swap_between_lstat_and_open_does_not_block_or_read(self):
        from control import Controller, Conflict
        proof=self.a/'evidence/proof.txt';original=os.open;swapped=False
        def swap(path,flags,*args,**kwargs):
            nonlocal swapped
            if str(path)==str(proof) and not swapped:
                swapped=True;proof.unlink();os.mkfifo(proof)
            return original(path,flags,*args,**kwargs)
        with patch('control.os.open',side_effect=swap), patch('control.hashlib.file_digest',side_effect=AssertionError('FIFO must not be read')):
            with self.assertRaises(Conflict):Controller(self.root).snapshot(proof)
        self.assertTrue(swapped)

    def test_unreadable_snapshot_yields_stale_and_doctor_report(self):
        from control import Controller
        self.publish(self.a);proof=self.a/'evidence/proof.txt';snapshot=Controller.snapshot
        def denied(control,path,*args,**kwargs):
            if Path(path)==proof:raise PermissionError('injected permission denial')
            return snapshot(control,path,*args,**kwargs)
        with patch.object(Controller,'snapshot',new=denied):
            self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')
            doctor=Controller(self.root).doctor()
        self.assertEqual(doctor['status'],'FAIL')
        self.assertIn('HANDOFF_STALE',{i['code'] for i in doctor['issues']})

    def test_large_observe_only_evidence_is_explicitly_unproven_without_reading(self):
        from control import Controller
        path=self.a/'evidence/large.external'
        with path.open('wb') as f:f.truncate(65*1024*1024)
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        self.assertIsNone(row['content_hash'])
        self.publish(self.a)
        value=json.loads((self.a/'handoff.json').read_text())
        item=next(a for a in value['artifacts'] if a['path']=='evidence/large.external')
        self.assertIsNone(item['sha256'])
        self.assertEqual(item['verification'],'NOT_PROVEN_CONTENT_HASH')
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')

    def test_observe_only_symlink_is_recorded_without_following_target(self):
        from control import Controller
        target=self.root/'external-private';target.write_text('preserve external bytes')
        link=self.a/'evidence/reference';link.symlink_to(target)
        c=Controller(self.root);row=c.register(str(link),category='external')['artifacts'][0]
        self.assertEqual(row['details']['physical']['kind'],'link')
        self.publish(self.a)
        value=json.loads((self.a/'handoff.json').read_text())
        item=next(a for a in value['artifacts'] if a['path']=='evidence/reference')
        self.assertEqual(item['verification'],'NOT_PROVEN_LINK_TARGET_CONTENT')
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')
        self.assertEqual(target.read_text(),'preserve external bytes')

    def test_missing_external_reference_can_be_retired_without_touching_owner(self):
        from control import Controller, Conflict
        path=self.a/'evidence/external';path.write_text('synthetic external')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        path.unlink()
        with self.assertRaises(Conflict):self.publish(self.a)
        result=c.retire_reference(row['artifact_id'],row['revision'],'external owner withdrew evidence')
        changed=result['artifacts'][0]
        self.assertFalse(changed['required']);self.assertTrue(changed['observe_only'])
        self.assertFalse(path.exists())
        self.publish(self.a)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'PASS_FRESH')
        self.assertFalse(any(i.get('artifact_id')==row['artifact_id'] and i['code']=='MISSING_ARTIFACT' for i in c.doctor()['issues']))

    def test_retire_external_reference_checks_revision_permission_and_reason(self):
        from control import Controller, Conflict
        path=self.a/'evidence/external';path.write_text('preserve')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        for revision,reason in [(row['revision']+1,'reason'),(row['revision'],'  ')]:
            with self.assertRaises(Conflict):c.retire_reference(row['artifact_id'],revision,reason)
        with patch.dict(os.environ,{'OPENCODE_WORKSPACE_AGENT':'research'}):
            with self.assertRaises(Conflict):c.retire_reference(row['artifact_id'],row['revision'],'reason')
        self.assertTrue(c.read()['artifacts'][row['artifact_id']]['required'])
        self.assertEqual(path.read_text(),'preserve')

    def test_retired_present_reference_is_not_opened_or_pinned(self):
        from control import Controller
        path=self.a/'evidence/external';path.write_text('preserve owner data')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        original=Controller.snapshot
        def guard(control,p,*args,**kwargs):
            if Path(p)==path:raise AssertionError('retirement must not inspect external content')
            return original(control,p,*args,**kwargs)
        with patch.object(Controller,'snapshot',new=guard):
            c.retire_reference(row['artifact_id'],row['revision'],'no longer needed')
            self.publish(self.a)
            self.assertEqual(handoff.inspect(self.root,self.a)['status'],'PASS_FRESH')
            self.assertFalse(any(i.get('artifact_id')==row['artifact_id'] for i in c.doctor()['issues']))
        self.assertEqual(path.read_text(),'preserve owner data')

    def test_retire_reference_rejects_managed_artifacts(self):
        from control import Controller, Conflict
        self.publish(self.a);c=Controller(self.root);row=next(r for r in c.read()['artifacts'].values() if r['canonical_path']==str(self.a/'evidence/proof.txt'))
        with self.assertRaises(Conflict):c.retire_reference(row['artifact_id'],row['revision'],'not external')
        self.assertTrue(c.read()['artifacts'][row['artifact_id']]['required'])

    def test_retired_reference_can_be_required_again_without_reading_content(self):
        from control import Controller
        path=self.a/'evidence/external';path.write_text('preserve owner data')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        retired=c.retire_reference(row['artifact_id'],row['revision'],'temporarily not needed')['artifacts'][0]
        original=Controller.snapshot
        def guard(control,p,*args,**kwargs):
            if Path(p)==path:raise AssertionError('require must not read external content')
            return original(control,p,*args,**kwargs)
        with patch.object(Controller,'snapshot',new=guard):
            restored=c.require_reference(row['artifact_id'],retired['revision'],'needed again')['artifacts'][0]
        self.assertTrue(restored['required']);self.assertEqual(path.read_text(),'preserve owner data')
        self.publish(self.a);self.assertEqual(handoff.inspect(self.root,self.a)['status'],'PASS_FRESH')

    def test_require_reference_refuses_missing_stale_and_readonly(self):
        from control import Controller, Conflict
        path=self.a/'evidence/external';path.write_text('preserve')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        retired=c.retire_reference(row['artifact_id'],row['revision'],'temporary')['artifacts'][0]
        with self.assertRaises(Conflict):c.require_reference(row['artifact_id'],retired['revision']+1,'reason')
        with patch.dict(os.environ,{'OPENCODE_WORKSPACE_AGENT':'research'}):
            with self.assertRaises(Conflict):c.require_reference(row['artifact_id'],retired['revision'],'reason')
        path.unlink()
        with self.assertRaises(Conflict):c.require_reference(row['artifact_id'],retired['revision'],'reason')
        self.assertFalse(c.read()['artifacts'][row['artifact_id']]['required']);self.assertFalse(c.read()['pending'])

    def test_requiring_a_changed_reference_does_not_bless_changed_content(self):
        from control import Controller, Conflict
        path=self.a/'evidence/external';path.write_text('original')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        retired=c.retire_reference(row['artifact_id'],row['revision'],'temporary')['artifacts'][0]
        path.write_text('changed by owner')
        c.require_reference(row['artifact_id'],retired['revision'],'needed again')
        with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual(path.read_text(),'changed by owner')

    def test_retire_reference_cli_updates_only_reference_metadata(self):
        from control import Controller
        with tempfile.TemporaryDirectory(prefix='oc-retire-cli-') as d:
            home=Path(d);root=home/'opencode';(root/'work').mkdir(parents=True)
            pkg=Path(files.new_task(root,'cli')['directory']);path=pkg/'evidence/reference';path.write_text('owned elsewhere')
            c=Controller(root);row=c.register(str(path),category='external')['artifacts'][0]
            cmd=[sys.executable,'-B',str(Path(files.__file__)),'--home',str(home),'--json','retire-reference',row['artifact_id'],'--expect',str(row['revision']),'--reason','owner withdrew reference']
            result=subprocess.run(cmd,capture_output=True,text=True,env={**os.environ,'OPENCODE_WORKSPACE_AGENT':'build','OPENCODE_FILES_BOUND_HOME':str(home)},timeout=30)
            self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(json.loads(result.stdout)['status'],'COMMITTED')
            retired=c.read()['artifacts'][row['artifact_id']];self.assertFalse(retired['required']);self.assertEqual(path.read_text(),'owned elsewhere')
            cmd=[sys.executable,'-B',str(Path(files.__file__)),'--home',str(home),'--json','require-reference',row['artifact_id'],'--expect',str(retired['revision']),'--reason','needed again']
            result=subprocess.run(cmd,capture_output=True,text=True,env={**os.environ,'OPENCODE_WORKSPACE_AGENT':'build','OPENCODE_FILES_BOUND_HOME':str(home)},timeout=30)
            self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(json.loads(result.stdout)['status'],'COMMITTED')
            self.assertTrue(c.read()['artifacts'][row['artifact_id']]['required']);self.assertEqual(path.read_text(),'owned elsewhere')

    def test_retire_reference_concurrent_processes_only_one_succeeds(self):
        from control import Controller
        path=self.a/'evidence/external';path.write_text('preserve')
        c=Controller(self.root);row=c.register(str(path),category='external')['artifacts'][0]
        script="from control import Controller,Conflict;import sys\ntry: print(Controller(sys.argv[1]).retire_reference(sys.argv[2],int(sys.argv[3]),'concurrent fixture')['status'])\nexcept Conflict: print('CONFLICT')"
        argv=[sys.executable,'-B','-c',script,str(self.root),row['artifact_id'],str(row['revision'])]
        children=[subprocess.Popen(argv,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,cwd=Path(files.__file__).parent) for _ in range(2)]
        outcomes=[]
        for child in children:
            out,err=child.communicate(timeout=30);self.assertEqual(child.returncode,0,err);outcomes.append(out.strip())
        self.assertEqual(sorted(outcomes),['COMMITTED','CONFLICT']);self.assertEqual(path.read_text(),'preserve')

    def test_registered_evidence_replaced_by_symlink_is_refused(self):
        from control import Conflict
        self.publish(self.a);proof=self.a/'evidence/proof.txt';external=self.root/'external.txt';external.write_text('preserve')
        proof.unlink();proof.symlink_to(external)
        with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual(external.read_text(),'preserve')

    def test_missing_evidence_directory_is_refused(self):
        from control import Conflict
        self.publish(self.a);proof=self.a/'evidence/proof.txt'
        with proof.open('rb'):
            proof.unlink();(self.a/'evidence').rmdir()
            with self.assertRaises(Conflict):self.publish(self.a)

    def test_symlinked_evidence_directory_is_refused_without_touching_target(self):
        from control import Conflict
        self.publish(self.a);proof=self.a/'evidence/proof.txt';outside=self.root/'outside';outside.mkdir();(outside/'proof.txt').write_text('preserve')
        proof.unlink();(self.a/'evidence').rmdir();(self.a/'evidence').symlink_to(outside,target_is_directory=True)
        with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual((outside/'proof.txt').read_text(),'preserve')

    def test_registered_link_remains_valid_during_collection(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root)
        row=next(r for r in c.read()['artifacts'].values() if r['canonical_path']==str(self.a/'evidence/proof.txt'))
        link=self.a/'evidence/proof-link';c.link(row['artifact_id'],str(link))
        self.publish(self.a);self.assertTrue(link.is_symlink())

    def test_missing_required_external_evidence_cannot_disappear_from_handoff(self):
        from control import Controller, Conflict
        c=Controller(self.root);external=self.a/'evidence/external.txt';external.write_text('synthetic external reference')
        c.register(str(external),category='external');self.publish(self.a)
        with external.open('rb'):
            external.unlink()
            with self.assertRaises(Conflict):self.publish(self.a)

    def test_external_evidence_drift_does_not_become_fresh(self):
        from control import Controller, Conflict
        c=Controller(self.root);external=self.a/'evidence/external.txt';external.write_text('before')
        row=c.register(str(external),category='external')['artifacts'][0];self.publish(self.a);external.write_text('after')
        with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual(c.read()['artifacts'][row['artifact_id']]['revision'],row['revision'])
        self.assertEqual(external.read_text(),'after')

    def test_unregistered_fifo_in_evidence_is_refused_without_opening(self):
        from control import Conflict
        fifo=self.a/'evidence/pipe';os.mkfifo(fifo)
        with self.assertRaises(Conflict):self.publish(self.a)
        self.assertTrue(fifo.exists())

    def test_finish_with_missing_required_artifact_preserves_package_state(self):
        from control import Controller, Conflict
        self.publish(self.a);c=Controller(self.root);proof=self.a/'evidence/proof.txt'
        with proof.open('rb'):
            proof.unlink()
            with self.assertRaises(Conflict):c.package_finish(self.a,'complete')
        self.assertEqual(c.package_value(c.package_at(self.a))['state'],'active')

    def test_handoff_rejects_drift_after_collection_before_snapshot(self):
        from control import Controller, Conflict
        self.publish(self.a);proof=self.a/'evidence/proof.txt';before=(self.a/'handoff.json').read_bytes()
        collect=Controller.collect_package
        def drift(control,directory,*args,**kwargs):
            result=collect(control,directory,*args,**kwargs)
            proof.write_text('unregistered post-collection change')
            return result
        with patch.object(Controller,'collect_package',new=drift):
            with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual((self.a/'handoff.json').read_bytes(),before)

    def test_inspect_detects_registry_hash_drift_even_if_file_matches_snapshot(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root);proof=self.a/'evidence/proof.txt';original=proof.read_bytes()
        row=next(r for r in c.read()['artifacts'].values() if r['canonical_path']==str(proof))
        proof.write_text('different accepted content');c.accept(row['artifact_id'],row['revision'],'isolated fixture')
        proof.write_bytes(original)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')

    def test_handoff_rejects_disappearance_after_collection(self):
        from control import Controller, Conflict
        self.publish(self.a);proof=self.a/'evidence/proof.txt';collect=Controller.collect_package
        def disappear(control,directory,*args,**kwargs):
            result=collect(control,directory,*args,**kwargs);proof.unlink();return result
        with proof.open('rb'),patch.object(Controller,'collect_package',new=disappear):
            with self.assertRaises(Conflict):self.publish(self.a)

    def test_handoff_rejects_parent_symlink_after_collection(self):
        from control import Controller, Conflict
        self.publish(self.a);outside=self.root/'outside';outside.mkdir();(outside/'proof.txt').write_text('preserve')
        collect=Controller.collect_package
        def replace_parent(control,directory,*args,**kwargs):
            result=collect(control,directory,*args,**kwargs)
            (self.a/'evidence').rename(self.a/'tmp/saved-evidence')
            (self.a/'evidence').symlink_to(outside,target_is_directory=True)
            return result
        with patch.object(Controller,'collect_package',new=replace_parent):
            with self.assertRaises(Conflict):self.publish(self.a)
        self.assertEqual((outside/'proof.txt').read_text(),'preserve')

    def test_handoff_never_reverts_concurrent_package_finish(self):
        from control import Controller, Conflict
        self.publish(self.a);before=(self.a/'handoff.json').read_bytes();original=Controller.bundle;injected=False
        def concurrent(control,*args,**kwargs):
            nonlocal injected
            if not injected:
                injected=True;Controller(self.root).package_finish(self.a,'partial')
            return original(control,*args,**kwargs)
        with patch.object(Controller,'bundle',new=concurrent):
            with self.assertRaises(Conflict):self.publish(self.a)
        self.assertTrue(injected)
        c=Controller(self.root);self.assertEqual(c.package_value(c.package_at(self.a))['state'],'partial')
        self.assertEqual((self.a/'handoff.json').read_bytes(),before)

    def test_bundle_precommit_drift_cleans_only_owned_stage_and_allows_retry(self):
        from control import Controller, Conflict
        self.publish(self.a);c=Controller(self.root);target=self.a/'HANDOFF.md'
        before=target.read_bytes();target.write_text('synthetic drift')
        operation='fixture-stage-retry';staging=c.store/'staging'
        with self.assertRaises(Conflict):c.bundle('test.retry',{target:b'replacement'},operation_id=operation)
        self.assertFalse(list(staging.glob(operation+'.*')))
        self.assertEqual(target.read_text(),'synthetic drift')
        target.write_bytes(before)
        self.assertEqual(c.bundle('test.retry',{target:b'replacement'},operation_id=operation)['status'],'COMMITTED')
        self.assertEqual(target.read_bytes(),b'replacement')

    def test_bundle_outer_validation_failure_cleans_stage_before_retry(self):
        from control import Controller, Conflict
        self.publish(self.a);c=Controller(self.root);target=self.a/'HANDOFF.md'
        before=target.read_bytes();operation='fixture-validation-retry';staging=c.store/'staging'
        with patch.object(c,'invariants',side_effect=[None,None,Conflict('injected outer validation failure')]):
            with self.assertRaises(Conflict):c.bundle('test.retry',{target:b'replacement'},operation_id=operation)
        self.assertFalse(list(staging.glob(operation+'.*')));self.assertEqual(target.read_bytes(),before)
        self.assertEqual(c.bundle('test.retry',{target:b'replacement'},operation_id=operation)['status'],'COMMITTED')

    def test_cleanup_failure_preserves_original_rejection(self):
        from control import Controller, Conflict
        self.publish(self.a);c=Controller(self.root);target=self.a/'HANDOFF.md';target.write_text('drift')
        with patch('control._PrepareStage.abort',side_effect=OSError('injected cleanup failure')):
            with self.assertRaises(Conflict) as error:c.bundle('test.retry',{target:b'replacement'},operation_id='fixture-cleanup-error')
        self.assertIn('drifted',str(error.exception));self.assertIsInstance(error.exception.__cause__,OSError)
        self.assertEqual(target.read_text(),'drift')

    def test_bundle_does_not_remove_an_existing_unowned_stage(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root);operation='fixture-owned-by-other'
        stage=c.store/'staging'/operation;stage.mkdir();(stage/'keep').write_text('keep')
        self.assertEqual(c.bundle('test.retry',{self.a/'HANDOFF.md':b'replacement'},operation_id=operation)['status'],'COMMITTED')
        self.assertEqual((stage/'keep').read_text(),'keep')

    def test_prepare_append_uncertainty_keeps_stage_for_recovery(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root);target=self.a/'HANDOFF.md';operation='fixture-append-uncertain'
        original=c.append
        def append_then_fail(*args,**kwargs):
            result=original(*args,**kwargs)
            if args[0]=='PREPARE':raise OSError('injected error after durable append')
            return result
        with patch.object(c,'append',side_effect=append_then_fail):
            with self.assertRaises(OSError):c.bundle('test.retry',{target:b'replacement'},operation_id=operation)
        stages=list((c.store/'staging').glob(operation+'.*'));self.assertEqual(len(stages),1)
        self.assertTrue((stages[0]/'0').is_file())
        self.assertIn(operation,c.read()['pending'])
        self.assertEqual(c.bundle('test.retry',{target:b'replacement'},operation_id=operation)['status'],'COMMITTED')
        self.assertEqual(target.read_bytes(),b'replacement')

    def test_register_source_failure_cleans_stage_and_same_id_retries(self):
        from control import Controller, Conflict
        c=Controller(self.root);source=self.a/'tmp/missing';target=self.a/'evidence/retry'
        operation='fixture-register-retry'
        with self.assertRaises(Conflict):c.register(str(target),source=str(source),operation_id=operation)
        self.assertFalse(list((c.store/'staging').glob(operation+'.*')));self.assertFalse(target.exists())
        source.write_text('settled')
        self.assertEqual(c.register(str(target),source=str(source),operation_id=operation)['status'],'COMMITTED')
        self.assertEqual(target.read_text(),'settled')

    def test_package_prepare_failure_cleans_stage_and_same_id_retries(self):
        from control import Controller
        c=Controller(self.root);operation='fixture-package-retry'
        with patch.object(c,'snapshot',side_effect=OSError('injected snapshot failure')):
            with self.assertRaises(OSError):c.package_new('retry',operation_id=operation)
        self.assertFalse(list((c.store/'staging').glob(operation+'.*')))
        result=c.package_new('retry',operation_id=operation)
        self.assertTrue(Path(result['directory']).is_dir())

    def test_sigkill_after_stage_creation_allows_same_id_retry(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root);source=self.a/'tmp/kill-input';source.write_text('settled')
        target=self.a/'evidence/kill-output';handoff_path=self.a/'HANDOFF.md'
        script="""from pathlib import Path
import os,signal,sys
import control
original=control._PrepareStage.create
def pause(stage,op):
    result=original(stage,op);print('STAGE_READY',flush=True);signal.pause();return result
control._PrepareStage.create=pause
c=control.Controller(sys.argv[1]);mode,op=sys.argv[2:4]
if mode=='bundle':c.bundle('test.kill',{Path(sys.argv[4]):b'replacement'},operation_id=op)
elif mode=='register':c.register(sys.argv[4],source=sys.argv[5],operation_id=op)
else:c.package_new('kill-fixture',operation_id=op)
"""
        for mode in ('bundle','register','package'):
            with self.subTest(mode=mode):
                op='killed-before-prepare-'+mode
                child=subprocess.Popen([sys.executable,'-B','-c',script,str(self.root),mode,op,str(handoff_path if mode=='bundle' else target),str(source)],cwd=Path(files.__file__).parent,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                try:
                    ready,_,_=select.select([child.stdout],[],[],15)
                    self.assertTrue(ready,'fixture did not reach stage creation')
                    self.assertEqual(child.stdout.readline().strip(),'STAGE_READY')
                    os.kill(child.pid,signal.SIGKILL);child.communicate(timeout=15)
                    self.assertEqual(child.returncode,-signal.SIGKILL)
                finally:
                    if child.poll() is None:child.kill();child.communicate(timeout=15)
                orphan=list((c.store/'staging').glob(op+'.*'));self.assertEqual(len(orphan),1)
                self.assertNotIn(op,c.read()['pending'])
                if mode=='bundle':result=c.bundle('test.kill',{handoff_path:b'replacement'},operation_id=op)
                elif mode=='register':result=c.register(str(target),source=str(source),operation_id=op)
                else:result=c.package_new('kill-fixture',operation_id=op)
                self.assertEqual(result.get('status','COMMITTED'),'COMMITTED');self.assertTrue(orphan[0].is_dir())

    def test_handoff_refuses_concurrent_dependency_change_before_output(self):
        from control import Controller, Conflict
        self.publish(self.b,depends_on=[str(self.a)])
        before=(self.b/'handoff.json').read_bytes();original=Controller.bundle;injected=False
        def concurrent(control,*args,**kwargs):
            nonlocal injected
            if not injected:
                injected=True;Controller(self.root).package_finish(self.a,'partial')
            return original(control,*args,**kwargs)
        with patch.object(Controller,'bundle',new=concurrent):
            with self.assertRaises(Conflict):self.publish(self.b,depends_on=[str(self.a)])
        self.assertTrue(injected)
        self.assertEqual((self.b/'handoff.json').read_bytes(),before)

    def test_collection_guard_holds_lock_against_another_process(self):
        from control import Controller
        self.publish(self.a);c=Controller(self.root);state=c.read();root=self.a
        expected={r['canonical_path']:r for r in state['artifacts'].values()
                  if Path(r['canonical_path']).is_relative_to(root)}
        mine=self.a/'evidence/owned.txt';mine.write_text('owned')
        other=self.b/'tmp/other.txt';other.write_text('other')
        script="""import contextlib,sys
from control import Controller
original=Controller.locked
@contextlib.contextmanager
def notified(self):
 print('LOCK_ATTEMPTED',flush=True)
 with original(self):yield
Controller.locked=notified
Controller(sys.argv[1]).register(sys.argv[2],category='artifact')
"""
        children=[];observed=[]
        class ObservedSnapshot(dict):
            def __ne__(self,actual):
                p=subprocess.Popen([sys.executable,'-B','-c',script,str(c.root),str(other)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                children.append(p)
                if p.stdout.readline().strip()!='LOCK_ATTEMPTED':raise AssertionError('competing process did not start')
                try:p.wait(timeout=.3);observed.append(False)
                except subprocess.TimeoutExpired:observed.append(True)
                return dict.__ne__(self,actual)
        try:
            c.register(str(mine),category='artifact',_package_guard=(root,ObservedSnapshot(expected)))
            self.assertEqual(observed,[True],'the other process must wait while the snapshot guard runs')
            out,err=children[0].communicate(timeout=10);self.assertEqual(children[0].returncode,0,err)
            rows=c.read()['artifacts'].values()
            self.assertTrue(any(r['canonical_path']==str(mine) for r in rows))
            self.assertTrue(any(r['canonical_path']==str(other) for r in c.read()['artifacts'].values()))
        finally:
            for p in children:
                if p.poll() is None:p.kill();p.communicate()
    def test_external_large_private_backup_does_not_block_handoff_refresh(self):
        from control import Controller
        c=Controller(self.root); backup=self.a/'backups/db.private'
        with backup.open('wb') as out: out.truncate(65*1024*1024)
        row=c.register(str(backup),category='external')['artifacts'][0]
        self.publish(self.a)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'PASS_FRESH')
        self.assertEqual(c.read()['artifacts'][row['artifact_id']]['revision'],row['revision'])
        self.assertNotIn('db.private',(self.a/'HANDOFF.md').read_text())

    def test_refresh_does_not_adopt_changed_observe_only_backup(self):
        from control import Controller
        c=Controller(self.root); backup=self.a/'backups/external.txt';backup.write_text('before')
        row=c.register(str(backup),category='external')['artifacts'][0];backup.write_text('after')
        self.publish(self.a)
        after=c.read()['artifacts'][row['artifact_id']]
        self.assertEqual((after['revision'],after['content_hash']),(row['revision'],row['content_hash']))

    def test_unregistered_large_backup_still_requires_explicit_reference(self):
        from control import Conflict
        backup=self.a/'backups/unregistered.private'
        with backup.open('wb') as out:out.truncate(65*1024*1024)
        with self.assertRaisesRegex(Conflict,'64 MiB'):self.publish(self.a)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='oc-handoff-')
        self.root = Path(self.temp.name); (self.root/'work').mkdir()
        self.a = Path(files.new_task(self.root, 'producer')['directory'])
        self.b = Path(files.new_task(self.root, 'consumer')['directory'])
        (self.a/'evidence/proof.txt').write_text('real retained bytes')

    def tearDown(self):
        self.temp.cleanup()

    def publish(self, directory, **extra):
        return handoff.publish(self.root, directory, {'objective':'Independent continuation',
            'next_actions':['Inspect exact source before deployment'],
            'checks':[{'name':'deployment','result':'NOT_TESTED','evidence':[]}], **extra}, files.write_json)

    def test_handoff_names_folders_agents_added_and_who_took_the_package_over(self):
        from control import Controller
        self.publish(self.a)
        self.assertNotIn('其他文件夹', (self.a/'HANDOFF.md').read_text())
        self.assertNotIn('接手自', (self.a/'HANDOFF.md').read_text())
        (self.a/'acceptance/run-11/evidence').mkdir(parents=True)
        (self.a/'acceptance/run-11/evidence/screen.mp4').write_text('video')
        (self.a/'acceptance/run-11/notes.md').write_text('notes')
        (self.a/'NOTES.md').write_text('loose file')
        Controller(self.root).package_finish(self.a, 'partial')
        taken = Controller(self.root).package_continue(self.a, 'ses_later')
        self.assertEqual(taken['handoff'], str(self.a/'HANDOFF.md'))
        self.publish(self.a)
        text = (self.a/'HANDOFF.md').read_text()
        self.assertIn('## 其他文件夹\n\n标准目录之外的内容，账本不记录，以磁盘为准：\n\n- NOTES.md\n- acceptance/ — 2 个文件\n', text)
        self.assertIn('- 接手自: UNBOUND（当时状态 partial，' + taken['continued']['at'] + '）', text)
        self.assertEqual(handoff.inspect(self.root, self.a)['status'], 'PASS_FRESH')

    def test_readable_handoff_and_freshness_changes(self):
        self.publish(self.a)
        self.assertIn('NOT_TESTED', (self.a/'HANDOFF.md').read_text())
        self.assertEqual((self.a/'CLAUDE.md').read_text(), '@AGENTS.md\n')
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'PASS_FRESH')
        (self.a/'evidence/proof.txt').write_text('changed')
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')
        self.publish(self.a)
        (self.a/'logs/new.log').write_text('new evidence')
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')

    def test_tracked_context_change_requires_snapshot_refresh(self):
        self.publish(self.a)
        from control import Controller
        c=Controller(self.root);p=str(self.a/'handoff-context.json')
        c.native_prepare([p],{},'context-update',{'agent':'build'})
        (self.a/'handoff-context.json').write_text('{"objective":"new authored intent"}')
        c.native_finish('context-update',True)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'NOT_PROVEN_STALE')
        self.assertIn('HANDOFF_STALE',{i['code'] for i in c.doctor()['issues']})

    def test_cli_registered_and_historical_unknown_context_are_exported_by_canonical_path(self):
        from control import Controller
        c=Controller(self.root);p=self.a/'evidence/published.txt';p.write_text('published by CLI')
        row=c.register(str(p),'report','generated')['artifacts'][0]
        self.assertEqual(row['work_package_id'],c.package_at(self.a)['artifact_id'])
        # A moved artifact keeps its original producer context; the receiving handoff still indexes it.
        moved=c.mutate('move',row['artifact_id'],1,str(self.b/'evidence/published.txt'))['artifacts'][0]
        self.assertEqual(moved['work_package_id'],c.package_at(self.a)['artifact_id'])
        self.publish(self.b)
        value=json.loads((self.b/'handoff.json').read_text())
        self.assertIn(row['artifact_id'],[a['artifact_id'] for a in value['artifacts']])
        self.assertEqual(handoff.inspect(self.root,self.b)['status'],'PASS_FRESH')

    def test_python_bytecode_cache_is_not_handoff_evidence(self):
        cache=self.a/'ops/__pycache__';cache.mkdir();(cache/'fixture.pyc').write_bytes(b'ephemeral bytecode')
        self.publish(self.a)
        self.assertEqual(handoff.inspect(self.root,self.a)['status'],'PASS_FRESH')
        from control import Controller
        self.assertEqual(Controller(self.root).doctor()['critical'],0)

    def test_graph_cycle_refused_before_writing(self):
        self.publish(self.b, depends_on=[str(self.a)])
        graph=handoff.graph(self.root)
        self.assertLess(graph['dependency_order'].index(str(self.a)), graph['dependency_order'].index(str(self.b)))
        with self.assertRaisesRegex(ValueError,'cycle'):
            self.publish(self.a, depends_on=[str(self.b)])
        self.assertFalse((self.a/'handoff.json').exists())
        self.assertEqual(len(handoff.graph(self.root)['edges']),1)

    def test_invalid_evidence_result_and_missing_dependency_refused(self):
        with self.assertRaises(ValueError):
            self.publish(self.a, checks=[{'name':'made-up','result':'healthy'}])
        with self.assertRaises((ValueError,FileNotFoundError)):
            self.publish(self.a, depends_on=[str(self.root/'missing')])
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.publish(self.a, checks=[{'name':'escape','result':'PASS','evidence':['../outside']}])
        self.assertFalse((self.a/'handoff.json').exists())

    def test_private_backups_excluded_and_existing_agent_rules_preserved(self):
        (self.a/'backups/token.private').write_text('SYNTHETIC_PRIVATE_FIXTURE')
        (self.a/'AGENTS.md').write_text('Existing project policy')
        self.publish(self.a, memory_refs=['scope:task/ref:opaque'])
        output=(self.a/'handoff.json').read_text()+(self.a/'HANDOFF.md').read_text()
        self.assertNotIn('token.private',output);self.assertNotIn('SYNTHETIC_PRIVATE_FIXTURE',output)
        self.assertEqual((self.a/'AGENTS.md').read_text(),'Existing project policy')
        self.assertIn('not a recall/retain receipt',output)

if __name__=='__main__':unittest.main()
