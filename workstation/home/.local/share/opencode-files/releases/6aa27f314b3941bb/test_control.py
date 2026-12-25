"""Failure-driven tests against real filesystem/processes, never the production workspace."""
import concurrent.futures
import copy
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from control import Controller, Conflict, encoded

CLI=Path(__file__).with_name('files.py')
class ControlTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='oc-control-');self.home=Path(self.temp.name)
        (self.home/'.opencode-disposable-fixture').touch()
        self.root=self.home/'opencode';self.c=Controller(self.root)
        self.package=Path(self.c.package_new('fixture',session='ses_fixture')['directory'])
    def tearDown(self):self.temp.cleanup()
    def create(self,name='a.txt',op=None):
        src=self.package/'tmp'/name;src.parent.mkdir(parents=True,exist_ok=True);src.write_text('original '+name)
        return self.c.register(str(self.package/'evidence'/name),source=str(src),operation_id=op)['artifacts'][0]
    def cli(self,*args,env=None):
        return subprocess.run([sys.executable,'-B',str(CLI),'--home',str(self.home),*args],
                              env={**(env or os.environ),'OPENCODE_FILES_BOUND_HOME':str(self.home)},capture_output=True,text=True)
    def clean(self):
        report=self.c.doctor();self.assertEqual(report['critical'],0,report)
    def test_lifecycle_stable_id_and_immutable_source(self):
        row=self.create();inspected=json.loads(self.cli('inspect',row['canonical_path']).stdout);self.assertEqual(inspected['artifact']['artifact_id'],row['artifact_id'])
        identity=row['artifact_id'];original=Path(row['canonical_path']).stat().st_ino
        row=self.c.mutate('move',identity,row['revision'],str(self.package/'deliverables/b.txt'))['artifacts'][0]
        row=self.c.mutate('archive',identity,row['revision'])['artifacts'][0]
        self.assertEqual(row['state'],'archived')
        row=self.c.mutate('restore',identity,row['revision'])['artifacts'][0]
        self.assertEqual(row['artifact_id'],identity);self.assertEqual(Path(row['canonical_path']).stat().st_ino,original)
        source=self.c.register(str(CLI),'source','source')['artifacts'][0]
        with self.assertRaisesRegex(Conflict,'observe-only'):self.c.mutate('archive',source['artifact_id'],1)
        self.clean()
    def test_idempotency_exact_request_and_mismatch(self):
        src=self.package/'tmp/input';src.write_text('a');dest=str(self.package/'evidence/a')
        a=self.c.register(dest,source=str(src),operation_id='fixture_once');count=len(self.c.history()['events'])
        b=self.c.register(dest,source=str(src),operation_id='fixture_once')
        self.assertEqual(a['artifacts'],b['artifacts']);self.assertEqual(len(self.c.history()['events']),count)
        with self.assertRaisesRegex(Conflict,'IDEMPOTENCY'):self.c.register(dest+'b',source=str(src),operation_id='fixture_once')
    def test_concurrent_register_inspect_and_conflicting_revision(self):
        def register(i):
            c=Controller(self.root);src=self.package/'tmp'/str(i);src.write_text(str(i))
            return c.register(str(self.package/'evidence'/str(i)),source=str(src))
        with concurrent.futures.ThreadPoolExecutor(2) as pool: rows=list(pool.map(register,range(2)))
        row=rows[0]['artifacts'][0]
        def move(i):
            try:return Controller(self.root).mutate('move',row['artifact_id'],row['revision'],str(self.package/'evidence'/('m'+str(i))))['status']
            except Conflict:return 'CONFLICT'
        with concurrent.futures.ThreadPoolExecutor(2) as pool:out=list(pool.map(move,range(2)))
        self.assertEqual(sorted(out),['COMMITTED','CONFLICT'])
        with concurrent.futures.ThreadPoolExecutor(2) as pool:self.assertEqual(list(pool.map(lambda _:Controller(self.root).read(),range(2)))[0],self.c.read())
        self.clean()
    def test_crash_recovery_at_all_durable_boundaries(self):
        for stage in ('after_prepare','after_filesystem','after_commit'):
            row=self.create(stage+'.txt');dest=self.package/'deliverables'/stage
            env={**os.environ,'OPENCODE_CONTROL_FIXTURE':'1','OPENCODE_CONTROL_FAILPOINT':stage}
            result=self.cli('--operation-id','crash_'+stage,'move',row['artifact_id'],str(dest),'--expect','1',env=env)
            self.assertEqual(result.returncode,86,result.stderr)
            report=self.c.reconcile(True);self.assertFalse(report['conflicts'],report)
            current=self.c.read()['artifacts'][row['artifact_id']]
            self.assertEqual(current['canonical_path'],str(dest));self.assertTrue(dest.exists())
            self.clean()
    def test_ambiguous_interruption_preserves_both_objects(self):
        row=self.create();dest=self.package/'deliverables/a.txt'
        env={**os.environ,'OPENCODE_CONTROL_FIXTURE':'1','OPENCODE_CONTROL_FAILPOINT':'after_prepare'}
        self.assertEqual(self.cli('move',row['artifact_id'],str(dest),'--expect','1',env=env).returncode,86)
        dest.write_text('unrelated occupant');before=dest.read_bytes()
        report=self.c.reconcile(True);self.assertEqual(report['status'],'CONFLICT')
        self.assertEqual(dest.read_bytes(),before);self.assertTrue(Path(row['canonical_path']).exists())
    def test_recovery_drill_derived_stale_duplicate_dangling_invalid_missing(self):
        self.create();registry=self.c.registry;graph=self.root/'graph.json'
        for label in ('stale','duplicate','invalid'):
            original=registry.read_bytes();value=json.loads(original)
            if label=='stale':value['artifacts']={};registry.write_bytes(encoded(value))
            elif label=='duplicate':registry.write_bytes(original.replace(b'"artifacts":',b'"artifacts":{},"artifacts":',1))
            else:registry.write_text('{invalid')
            self.assertGreater(self.c.doctor()['critical'],0)
            self.assertEqual(self.c.reconcile(True)['doctor']['critical'],0)
            self.assertTrue(any((self.root/'control/forensics').iterdir()))
        graph.write_text('{"artifact_edges":[{"to":"dangling"}]}')
        self.assertIn('GRAPH_STALE',[i['code'] for i in self.c.doctor()['issues']])
        self.c.reconcile(True);graph.unlink();self.assertGreater(self.c.doctor()['critical'],0)
        self.c.reconcile(True);self.clean()
    def test_orphan_archive_mismatch_and_hash_not_auto_accepted(self):
        row=self.create();p=Path(row['canonical_path']);p.write_text('unattributed change')
        orphan=self.package/'evidence/orphan';orphan.write_text('keep')
        report=self.c.doctor();codes={i['code'] for i in report['issues']};self.assertIn('HASH_MISMATCH',codes)
        # An active package's own new file waits for collection: a warning, not drift.
        self.assertIn('PENDING_COLLECTION',codes);self.assertEqual({i['severity'] for i in report['issues'] if i['code']=='PENDING_COLLECTION'},{'warning'})
        self.c.reconcile(True);self.assertEqual(p.read_text(),'unattributed change')
        with self.assertRaisesRegex(Conflict,'BYTES_DRIFT'):self.c.mutate('archive',row['artifact_id'],1)
        self.c.accept(row['artifact_id'],1,'fixture explicitly accepts observed bytes')
        self.c.register(str(orphan));self.clean()
    def drifted(self,row,text='shell append\n'):
        p=Path(row['canonical_path'])
        with p.open('a') as f:f.write(text)
        return p,hashlib.sha256(p.read_bytes()).hexdigest()
    def test_drift_refusal_names_hashes_and_a_command_that_recovers(self):
        row=self.create();expected=row['content_hash'];p,found=self.drifted(row)
        def attempt():
            return self.c.native_prepare([str(p)],{},'op_drift_native',{'session_id':'ses_fixture','tool_call_id':'call_1','agent':'build'})
        with self.assertRaises(Conflict) as caught:attempt()
        text,details=str(caught.exception),caught.exception.details
        self.assertTrue(text.startswith('BYTES_DRIFT:'))
        self.assertIn(expected,text);self.assertIn(found,text);self.assertIn(str(p),text)
        self.assertEqual((details['expected_sha256'],details['observed_sha256'],details['native_leaf_started']),(expected,found,False))
        command=details['recovery_command']
        self.assertEqual(command.split()[:5],['opencode-files','accept',row['artifact_id'],'--expect',str(row['revision'])])
        self.assertIn(command,text);self.assertRegex(text,r'records the current bytes as (the )?intended')
        # The refusal is the safety behaviour: nothing was accepted or written by refusing.
        now=self.c.read()['artifacts'][row['artifact_id']]
        self.assertEqual((now['revision'],now['content_hash']),(row['revision'],expected))
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),found)
        # Exactly what the refusal says to run, through the real CLI.
        ran=self.cli(*shlex.split(command)[1:]);self.assertEqual(ran.returncode,0,ran.stderr)
        accepted=self.c.read()['artifacts'][row['artifact_id']]
        self.assertEqual((accepted['revision'],accepted['content_hash']),(row['revision']+1,found))
        self.assertEqual(accepted['provenance']['previous_hash'],expected)
        self.assertEqual(accepted['provenance']['generator'],'UNKNOWN')
        self.assertEqual(p.read_bytes().endswith(b'shell append\n'),True)
        attempt();self.c.native_finish('op_drift_native',False)
    def test_drift_refusal_on_a_lifecycle_move_names_the_same_recovery(self):
        row=self.create();_,found=self.drifted(row)
        with self.assertRaises(Conflict) as caught:self.c.mutate('archive',row['artifact_id'],row['revision'])
        self.assertIn(found,str(caught.exception));self.assertIn(f"opencode-files accept {row['artifact_id']} --expect {row['revision']}",str(caught.exception))
    def test_drift_refusal_offers_accept_only_where_accept_would_work(self):
        row=self.create();p=Path(row['canonical_path']);expected=row['content_hash'];p.unlink()
        with self.assertRaises(Conflict) as caught:self.c.native_prepare([str(p)],{},'op_drift_gone',{})
        text,details=str(caught.exception),caught.exception.details
        self.assertTrue(text.startswith('BYTES_DRIFT:'));self.assertIn(expected,text)
        self.assertNotIn('--expect',text);self.assertNotIn('recovery_command',details)
        self.assertIsNone(details['observed_sha256']);self.assertIn('missing',text)
        with self.assertRaisesRegex(Conflict,'existing regular file'):self.c.accept(row['artifact_id'],row['revision'],'proves the refusal above is honest')
        other=self.create('b.txt');q=Path(other['canonical_path'])
        self.c.mutate('archive',other['artifact_id'],other['revision'])
        archived=self.c.read()['artifacts'][other['artifact_id']];r=Path(archived['canonical_path'])
        r.chmod(0o644);r.write_text('changed in archive')
        with self.assertRaises(Conflict) as caught:self.c.mutate('restore',other['artifact_id'],archived['revision'])
        self.assertNotIn('--expect',str(caught.exception))
        with self.assertRaisesRegex(Conflict,'cannot accept'):self.c.accept(other['artifact_id'],archived['revision'],'proves the refusal above is honest')
    def test_doctor_hash_mismatch_gives_the_same_exact_recovery_and_never_accepts(self):
        row=self.create();expected=row['content_hash'];p,found=self.drifted(row)
        issue=next(i for i in self.c.doctor()['issues'] if i['code']=='HASH_MISMATCH')
        self.assertEqual((issue['expected_sha256'],issue['observed_sha256']),(expected,found))
        self.assertIn(f"opencode-files accept {row['artifact_id']} --expect {row['revision']}",issue['next_action'])
        self.assertEqual(self.c.read()['artifacts'][row['artifact_id']]['content_hash'],expected)
    def test_torn_tail_append_only_repair_and_corrupt_history_refused(self):
        self.create();raw=self.c.ledger.read_bytes();fragment=b'{"schema":"torn';self.c.ledger.write_bytes(raw+fragment)
        self.assertIn('LEDGER_FRAGMENT',{i['code'] for i in self.c.doctor()['issues']})
        self.c.reconcile(True);self.assertTrue(self.c.ledger.read_bytes().startswith(raw+fragment));self.clean()
        raw=self.c.ledger.read_bytes();lines=raw.splitlines(keepends=True);lines[0]=lines[0].replace(b'initialize',b'corruption')
        self.c.ledger.write_bytes(b''.join(lines))
        self.assertEqual(self.c.doctor()['status'],'FAIL')
        with self.assertRaises(Conflict):self.c.reconcile(True)
    def test_historical_inode_reuse_is_not_a_live_hardlink(self):
        first=self.create('former.txt');second=self.create('current.txt')
        state=self.c.read();a=state['artifacts'][first['artifact_id']];b=state['artifacts'][second['artifact_id']]
        # Model a ledger snapshot made before the first file was removed and its inode reused.
        a['details']['physical']=dict(b['details']['physical'])
        old=Path(first['canonical_path']);old.unlink()
        self.c.invariants(state)
        # Simultaneous live aliases remain forbidden, even with an older physical snapshot.
        os.link(second['canonical_path'],old)
        with self.assertRaisesRegex(Conflict,'Two artifact IDs claim one physical object'):
            self.c.invariants(state)

    def test_unreadable_historical_alias_does_not_corrupt_ledger_fold(self):
        from unittest.mock import patch
        first=self.create('inaccessible.txt');second=self.create('accessible.txt')
        state=self.c.read();a=state['artifacts'][first['artifact_id']];b=state['artifacts'][second['artifact_id']]
        a['details']['physical']=dict(b['details']['physical'])
        original=Path.lstat
        def lstat(p,*args,**kwargs):
            if str(p)==first['canonical_path']:raise PermissionError('inaccessible parent')
            return original(p,*args,**kwargs)
        with patch.object(Path,'lstat',lstat):self.c.invariants(state)

    def test_symlink_hardlink_runtime_and_archive_isolation(self):
        row=self.create();external=self.home/'protected.db';external.write_text('protected')
        alias=self.package/'evidence/alias';alias.symlink_to(external)
        with self.assertRaisesRegex(Conflict,'symlink'):self.c.register(str(alias))
        alias.unlink();alias.parent.rmdir() if not list(alias.parent.iterdir()) else None
        linked=self.c.link(row['artifact_id'],str(self.package/'deliverables/link'))['artifacts'][0]
        self.assertEqual(linked['inputs'],[row['artifact_id']])
        hard=self.package/'evidence/hard';os.link(row['canonical_path'],hard)
        with self.assertRaisesRegex(Conflict,'identity'):self.c.register(str(hard))
        hard.unlink()
        with self.assertRaises(Conflict):self.c.register(str(external))
        (self.package/'evidence/escape').symlink_to(self.home,target_is_directory=True)
        with self.assertRaisesRegex(Conflict,'Symlink ancestor'):self.c.register(str(self.package/'evidence/escape/protected.db'))
        self.assertEqual(external.read_text(),'protected')
    def test_legacy_forged_rollback_never_moves_runtime(self):
        protected=self.home/'runtime/protected.db';protected.parent.mkdir();protected.write_text('db')
        from files import fingerprint
        record={'schema':'opencode.relocation/v1','home':str(self.home),'moves':[{'from':str(self.home/'exfiltrated.db'),'to':str(protected),'identity':fingerprint(protected)}]}
        with self.assertRaises(Conflict):self.c.legacy_transfer(record,False)
        self.assertEqual(protected.read_text(),'db')
    def test_lineage_cycle_dangling_and_duplicate_canonical(self):
        a=self.create();b=self.create('b.txt')
        self.c.relate(b['artifact_id'],1,[a['artifact_id']])
        with self.assertRaisesRegex(Conflict,'cycle'):self.c.relate(a['artifact_id'],1,[b['artifact_id']])
        with self.assertRaisesRegex(Conflict,'Dangling'):self.c.relate(a['artifact_id'],1,['art_'+'0'*32])
        self.c.relate(b['artifact_id'],2,supersedes=a['artifact_id'])
        third=self.create('third.txt')
        with self.assertRaisesRegex(Conflict,'predecessor'):self.c.relate(b['artifact_id'],3,supersedes=third['artifact_id'])
        self.clean()
    def test_native_success_failure_and_pending_lease(self):
        p=str(self.package/'evidence/native.txt');data=b'native';h=hashlib.sha256(data).hexdigest()
        self.c.native_prepare([p],{p:h},'native_once',{'session_id':'ses_f','tool_call_id':'call_f','agent':'build'})
        with self.assertRaisesRegex(Conflict,'BUSY'):self.c.register(p,source=str(CLI))
        Path(p).write_bytes(data);r=self.c.native_finish('native_once',True)
        self.assertEqual(r['artifacts'][0]['content_hash'],h);self.assertEqual(r['artifacts'][0]['session_id'],'ses_f')
        q=str(self.package/'evidence/fail.txt');self.c.native_prepare([q],{},'native_failure',{})
        self.assertEqual(self.c.native_finish('native_failure',False)['status'],'ABORTED');self.clean()
    def test_legacy_metadata_migration_and_archive_tree_drift(self):
        # An independent legacy home: adopt metadata without moving bytes or losing edges.
        legacy_home=self.home/'legacy';root=legacy_home/'opencode';a=root/'work/2026/old-a';b=root/'work/2026/old-b'
        for directory,deps in ((a,[]),(b,[str(a)])):
            (directory/'evidence').mkdir(parents=True)
            (directory/'evidence/proof').write_text('retained')
            (directory/'task.json').write_text(json.dumps({'schema':'opencode.task/v1','state':'complete','depends_on':deps}))
        archived=root/'archive/records/opencode-old-report';archived.mkdir(parents=True);(archived/'proof.md').write_text('old')
        c=Controller(root);before=(archived/'proof.md').stat().st_ino
        report=c.migrate(True);self.assertEqual(report['physical_moves'],0)
        self.assertEqual((archived/'proof.md').stat().st_ino,before)
        self.assertEqual(len(c.graph()['edges']),1);self.assertEqual(c.doctor()['critical'],0,c.doctor())
        c.migrate(True);self.assertEqual(len(c.read()['artifacts']),5)
        (archived/'proof.md').write_text('changed archive')
        self.assertIn('ARCHIVE_TREE_DRIFT',{i['code'] for i in c.doctor()['issues']})

    def test_unknown_archive_entry_and_malformed_semantic_ledger(self):
        p=self.root/'archive/orphan.txt';p.parent.mkdir(exist_ok=True);p.write_text('retain')
        self.assertIn('UNREGISTERED_LIFECYCLE_FILE',{i['code'] for i in self.c.doctor()['issues']})
        self.c.register(str(p),'historical-archive','archive');self.clean()
        before=self.c.ledger.read_bytes()
        with self.c.locked(),self.assertRaises(Conflict):self.c.append('COMMIT','invalid-fixture','orphan-op',{})
        self.assertEqual(self.c.ledger.read_bytes(),before);self.clean()  # refused before it was written
        with patch.object(Controller,'apply',staticmethod(lambda *_:[])),self.c.locked():self.c.append('COMMIT','invalid-fixture','orphan-op',{})
        self.assertEqual(self.c.doctor()['status'],'FAIL')
        with self.assertRaises(Conflict):self.c.reconcile(True)

    def test_repository_a_package_made_is_writable_but_an_observed_one_is_not(self):
        """A session scaffolds a repository in its own package: native write/edit keeps working there, including
        every later invariant check. A repository the organizer only observes stays refused."""
        repo=self.package/'CS35';(repo/'.git').mkdir(parents=True)
        p=str(repo/'server/routes/group.routes.js');Path(p).parent.mkdir(parents=True)
        self.c.native_prepare([p],{},'repo-write',{'agent':'build'})
        Path(p).write_text('export const routes = []')
        self.assertEqual(self.c.native_finish('repo-write',True)['artifacts'][0]['class'],'generated')
        self.c.native_prepare([p],{},'repo-write-again',{'agent':'build'})
        Path(p).write_text('export const routes = [1]')
        self.c.native_finish('repo-write-again',True)
        observed=self.c.root/'archive'/'vendor';(observed/'.git').mkdir(parents=True)
        with self.assertRaisesRegex(Conflict,'Git worktree is observe-only'):self.c.owned(str(observed/'README.md'))
        self.clean()

    def test_an_existing_folder_cannot_be_registered_as_a_work_package(self):
        folder=self.root/'work/2026-01-01-made-by-hand';folder.mkdir();(folder/'notes.md').write_text('kept')
        self.assertIn('UNKNOWN_WORK_ENTRY',self.c.doctor()['codes'])
        before=self.c.ledger.read_bytes()
        for category in ('artifact','external'):
            with self.assertRaisesRegex(Conflict,'allocated with opencode-files new'):self.c.register(str(folder),'work_package',category)
        result=self.cli('register',str(folder),'--kind','work_package');self.assertEqual(result.returncode,1);self.assertIn('opencode-files new',result.stderr)
        # Nothing was committed: the workspace still reads, allocates and checks.
        self.assertEqual(self.c.ledger.read_bytes(),before);self.assertEqual(self.cli('status').returncode,0)
        self.c.package_new('still-works');self.assertEqual(self.c.doctor()['codes'],{'UNKNOWN_WORK_ENTRY':1})

    def test_ephemeral_not_promoted_and_native_backup_class(self):
        p=str(self.package/'backups/preimage.txt')
        self.c.native_prepare([p],{},'backup-write',{'agent':'build'})
        Path(p).write_text('private fixture preimage')
        row=self.c.native_finish('backup-write',True)['artifacts'][0]
        self.assertEqual(row['class'],'backup')
        for category in ('scratch','cache'):
            with self.assertRaisesRegex(Conflict,'Ephemeral'):self.c.register(str(self.package/'tmp/cache'),category=category)
        self.clean()

    def test_unreadable_historical_archive_remains_observe_only(self):
        root=self.home/'opaque/opencode';folder=root/'archive/backups/root-preimage';folder.mkdir(parents=True)
        file=folder/'protected.before';file.write_text('opaque fixture');file.chmod(0)
        try:
            c=Controller(root);c.migrate(True);row=next(iter(c.read()['artifacts'].values()))
            self.assertTrue(row['observe_only']);self.assertEqual(row['provenance']['content_verification'],'NOT_PROVEN_UNREADABLE_CONTENT')
            self.assertEqual(c.doctor()['critical'],0,c.doctor())
            with self.assertRaisesRegex(Conflict,'observe-only'):c.mutate('quarantine',row['artifact_id'],row['revision'])
        finally:file.chmod(0o600)

    def test_native_bound_home_and_internal_bridge_are_not_model_overrides(self):
        env={**os.environ,'OPENCODE_FILES_BOUND_HOME':str(self.home)}
        other=self.home/'other'
        result=subprocess.run([sys.executable,'-B',str(CLI),'--home',str(other),'new','escape'],env=env,capture_output=True,text=True)
        self.assertEqual(result.returncode,1);self.assertFalse(other.exists())
        result=self.cli('native-prepare',env=env)
        self.assertEqual(result.returncode,1);self.assertIn('internal',result.stderr)

    def test_readonly_role_gc_and_schema(self):
        env={**os.environ,'OPENCODE_WORKSPACE_AGENT':'plan'}
        self.assertEqual(self.cli('new','denied',env=env).returncode,1)
        self.assertEqual(self.cli('doctor','--json',env=env).returncode,0)
        self.assertEqual(self.c.gc()['status'],'DRY_RUN')
        with self.assertRaises(Conflict):self.c.gc(True)
        from control import validate,SCHEMA
        row=self.create();row['class']='memory'
        with self.assertRaises(Conflict):validate(row,SCHEMA['$defs']['artifact'])

if __name__=='__main__':unittest.main()
