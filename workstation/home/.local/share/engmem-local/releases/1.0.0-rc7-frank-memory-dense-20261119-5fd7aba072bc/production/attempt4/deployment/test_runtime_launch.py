"""Actual isolated bootstrap, TS worker and dependency-drift negative cases."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tarfile
import unittest

BASE=Path(__file__).resolve().parent;REPO=BASE.parents[2]


def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def fixture(root,*,actual_environment=False):
    release=root/'rc7';release.mkdir()
    shutil.copytree(REPO/'engmem',release/'engmem',ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('runtime_launch.py','prepare_production.py','container_service.py','readiness.py','prepare_owner_handoff.py'):
        target=release/'production/attempt4/deployment'/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(BASE/name,target)
    for name in ('release.py','restore_runtime.py'):
        target=release/'production/tools'/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(REPO/'production/tools'/name,target)
    ts=Path.home()/'.local/share/engineering-memory/node/node_modules/typescript'
    shutil.copytree(ts,release/'dependencies/node/typescript')
    if actual_environment:
        inventory=json.loads((BASE/'templates/python-runtime-inventory.json').read_text())
        memory=Path(inventory['runtimes'][0]['executable']);counter=Path(inventory['runtimes'][1]['executable'])
    else:
        runtimes=[]
        for name,packages in [('memory',('tokenizers','jedi','parso')),('counter',('jinja2','MarkupSafe','regex'))]:
            venv=root/name;python=venv/'bin/python';python.parent.mkdir(parents=True);python.symlink_to(Path(sys.executable).resolve())
            site=venv/'lib/python3.12/site-packages';site.mkdir(parents=True)
            controls=venv/'pyvenv.cfg';controls.write_text('fixture environment\n')
            entries={}
            for package in packages:
                relative=package.lower()+'/__init__.py';p=site/relative;p.parent.mkdir();p.write_text('# pinned fixture\n');files={relative:sha(p)}
                entries[package]={'version':'fixture','location':str(site),'files':files,'file_count':1,
                    'files_sha256':hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()}
            runtimes.append({'executable':str(python),'real_executable':str(python.resolve()),'executable_sha256':sha(python),
                'site_package_roots':[str(site)],'venv_files':{str(controls):sha(controls)},'packages':entries})
        inventory={'runtimes':runtimes};memory=root/'memory/bin/python';counter=root/'counter/bin/python'
    (release/'dependencies/python-runtime-inventory.json').write_text(json.dumps(inventory))
    files={str(p.relative_to(release)):sha(p) for p in release.rglob('*') if p.is_file()}
    manifest={'version':'1.0.0-rc7-runtime-fixture','source_commit':'fixture','files':files,
        'directories':sorted(str(p.relative_to(release)) for p in release.rglob('*') if p.is_dir()),'executables':[]}
    (release/'MANIFEST.json').write_text(json.dumps(manifest))
    for p in release.rglob('*'):p.chmod(0o555 if p.is_dir() else 0o444)
    release.chmod(0o555)
    return release,memory,counter,sha(release/'MANIFEST.json')


class RuntimeLaunchContracts(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.release,self.memory,self.counter,self.manifest=fixture(self.root)
        self.git=self.root/'git';self.git.mkdir()
        subprocess.run(['git','init','-q',str(self.git)],check=True,capture_output=True)
        p=self.git/'packages/core/src/id/id.ts';p.parent.mkdir(parents=True);p.write_text('export function generateID(value: string) { return value; }\nconst current = generateID("qualified");\n')
        self.output=self.root/'query.json'

    def tearDown(self):
        for p in self.release.rglob('*'):p.chmod(0o700 if p.is_dir() else 0o600)
        self.release.chmod(0o700);self.tmp.cleanup()

    def run_bootstrap(self,flags=None,release=None):
        selected=release or self.release
        return subprocess.run([str(self.memory),*(flags or ['-I','-S','-B']),str(selected/'production/attempt4/deployment/runtime_launch.py'),
            '--release',str(selected),'--manifest-sha256',self.manifest,'--counter-python',str(self.counter),
            '--entry','code-check','--code-root',str(self.git),'--state',str(self.root/'cache'),'--output',str(self.output)],
            capture_output=True,text=True,timeout=40,env={**os.environ,'HOME':str(self.root/'empty-home'),'ENGMEM_TYPESCRIPT':'/forbidden/external/typescript','PYTHONPATH':'/forbidden/external/product'})

    def test_actual_typescript_snapshot_uses_only_packaged_dependency_with_external_fallback_absent(self):
        result=self.run_bootstrap();self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        proof=json.loads(self.output.read_text());self.assertEqual(proof['status'],'PASS')
        self.assertEqual(proof['typescript'],str(self.release/'dependencies/node/typescript'))
        items=[item for item,sources in proof['result'] if item.get('freshness')=='current' and sources]
        self.assertTrue(items);self.assertTrue(items[0]['snapshot_identity'])
        self.assertEqual(items[0]['definition']['file'],'packages/core/src/id/id.ts')

    def test_mutated_packaged_typescript_is_rejected_before_any_query(self):
        p=self.release/'dependencies/node/typescript/lib/typescript.js';p.chmod(0o644);p.write_text('throw new Error("unqualified")')
        result=self.run_bootstrap();self.assertNotEqual(result.returncode,0);self.assertIn('immutable_runtime_changed',result.stderr)
        self.assertFalse(self.output.exists())

    def test_each_external_environment_is_verified_before_cli_or_query(self):
        for name in ('memory','counter'):
            p=self.root/name/'pyvenv.cfg';old=p.read_text();p.write_text('changed environment\n')
            result=self.run_bootstrap();self.assertNotEqual(result.returncode,0);self.assertIn('environment_control_changed',result.stderr)
            self.assertFalse(self.output.exists());p.write_text(old)

    def test_unexpected_release_file_or_symlink_cannot_fall_back_to_external_ts(self):
        self.release.chmod(0o755);extra=self.release/'unexpected.py';extra.write_text('unqualified');extra.chmod(0o444)
        result=self.run_bootstrap();self.assertNotEqual(result.returncode,0);self.assertIn('immutable_runtime_changed',result.stderr);extra.unlink()
        p=self.release/'dependencies/node/typescript/package.json';p.parent.chmod(0o755);p.unlink();p.symlink_to(self.root/'external-package.json')
        result=self.run_bootstrap();self.assertNotEqual(result.returncode,0);self.assertFalse(self.output.exists());p.unlink()

    def test_nonisolated_python_cannot_execute_site_startup_before_verification(self):
        result=self.run_bootstrap(['-B']);self.assertNotEqual(result.returncode,0);self.assertIn('isolated_no_site',result.stderr)
        self.assertFalse(self.output.exists())

    def recovery_bundle(self):
        bundle=self.root/'bundle';(bundle/'artifacts').mkdir(parents=True)
        archive=bundle/'artifacts/release-archive';manifest=json.loads((self.release/'MANIFEST.json').read_text())
        with tarfile.open(archive,'w') as handle:
            for name in [*manifest['directories'],*manifest['files'],'MANIFEST.json']:
                handle.add(self.release/name,arcname=name,recursive=False)
        copied=bundle/'artifacts/restore_runtime.py';shutil.copyfile(REPO/'production/tools/restore_runtime.py',copied)
        files={'artifacts/release-archive':sha(archive),'artifacts/restore_runtime.py':sha(copied)}
        (bundle/'private-manifest.json').write_text(json.dumps({'files':files}))
        (bundle/'receipt.json').write_text(json.dumps({'components':{'artifact:release-archive':{'sha256':sha(archive)}}}))
        return bundle,copied

    def test_independent_rc7_archive_restore_remains_exact_immutable_and_executes_packaged_ts(self):
        bundle,copied=self.recovery_bundle();target=self.root/'restored'
        result=subprocess.run([sys.executable,'-I','-B',str(copied),'--bundle',str(bundle),'--destination',str(target),
            '--archive-member','artifacts/release-archive','--expected-private-manifest-sha256',sha(bundle/'private-manifest.json'),
            '--expected-receipt-sha256',sha(bundle/'receipt.json')],capture_output=True,text=True,timeout=40)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(target.stat().st_mode&0o777,0o555)
        self.assertEqual((target/'MANIFEST.json').stat().st_mode&0o777,0o444)
        self.assertEqual((target/'engmem/code').stat().st_mode&0o777,0o555)
        result=self.run_bootstrap(release=target);self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        proof=json.loads(self.output.read_text());self.assertEqual(proof['typescript'],str(target/'dependencies/node/typescript'))

    def test_rc7_restore_rejects_nonprivate_parent_before_target_creation(self):
        bundle,copied=self.recovery_bundle();parent=self.root/'public';parent.mkdir(mode=0o755);parent.chmod(0o755);target=parent/'restored'
        result=subprocess.run([sys.executable,'-I','-B',str(copied),'--bundle',str(bundle),'--destination',str(target),
            '--archive-member','artifacts/release-archive','--expected-private-manifest-sha256',sha(bundle/'private-manifest.json'),
            '--expected-receipt-sha256',sha(bundle/'receipt.json')],capture_output=True,text=True,timeout=40)
        self.assertNotEqual(result.returncode,0);self.assertFalse(target.exists())


if __name__=='__main__':unittest.main()
