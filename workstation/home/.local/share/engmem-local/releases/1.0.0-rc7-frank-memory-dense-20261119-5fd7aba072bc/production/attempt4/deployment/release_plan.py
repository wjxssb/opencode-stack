"""Read-only rc7 package inventory; never build, activate or assign PASS gates.

Run with the existing memory Python interpreter and --summary for a concise
review. Without --summary, stdout is the proposed package manifest. Root must
finish the integration gates and supply reviewed deployment templates before
converting this plan into production/release-inputs.json.
"""
from __future__ import annotations
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat

ROOT=Path(__file__).resolve().parents[3]
COMPONENTS=('owner','engmem','adapter','configs','services','privacy','schema',
            'tokenizer','hindsight','pg','extractor','tencent_registry','code_provider')
IMAGES={
    'hindsight':'sha256:bf5159672a510f454761e4eecc5c06e13b4c1a7fff95360eafd9b4cd8165ca6e',
    'pg':'sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3',
    'tencent_registry':'sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30',
}


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def plan(repo,oci_receipt,templates,receipts,*,owner_binding=None,supervisor_package=None):
    packages=[];issues=[];targets=set();component_bindings=[]
    def add(source,target,component,*,expected=None,executable=False,role='runtime'):
        source=Path(source);relative=Path(target)
        if relative.is_absolute() or '..' in relative.parts or str(relative) in targets:
            raise ValueError('invalid_or_duplicate_package_target:'+str(relative))
        targets.add(str(relative))
        if not source.exists():
            issues.append({'component':component,'source':str(source),'target':str(relative),'reason':'MISSING'});return
        observed=source.lstat()
        if not stat.S_ISREG(observed.st_mode):
            issues.append({'component':component,'source':str(source),'reason':'NOT_AN_ORDINARY_FILE'});return
        actual=sha(source)
        if expected and actual!=expected:
            issues.append({'component':component,'source':str(source),'reason':'HISTORICAL_PIN_CHANGED'});return
        packages.append({'source':str(source.absolute()),'target':str(relative),'sha256':actual,
                         'bytes':observed.st_size,'executable':executable or bool(observed.st_mode & 0o111),
                         'component':component,'role':role})
    def tree(directory,target,component,*,role='runtime',suffixes=None):
        directory=Path(directory)
        if directory.is_symlink() or not directory.is_dir():
            issues.append({'component':component,'source':str(directory),'reason':'ORDINARY_DIRECTORY_REQUIRED'});return
        pending=[directory]
        while pending:
            current=pending.pop()
            for p in sorted(current.iterdir()):
                if p.name=='private':continue
                if p.name in ('__pycache__','.git','node_modules') and component!='code_provider':continue
                observed=p.lstat()
                if stat.S_ISLNK(observed.st_mode):
                    issues.append({'component':component,'source':str(p),'reason':'TREE_SYMLINK_REJECTED'});continue
                if stat.S_ISDIR(observed.st_mode):pending.append(p)
                elif stat.S_ISREG(observed.st_mode):
                    if suffixes is None or p.suffix in suffixes:
                        add(p,Path(target)/p.relative_to(directory),component,role=role)
                else:issues.append({'component':component,'source':str(p),'reason':'TREE_SPECIAL_FILE_REJECTED'})

    binding_path=(Path(owner_binding) if owner_binding else repo/'production/attempt4/owner/evidence/source-binding.json').absolute()
    if binding_path.resolve()!=binding_path or not binding_path.is_file():raise ValueError('ordinary_owner_binding_required')
    binding=json.loads(binding_path.read_text())
    owner_source=Path(binding.get('maintained_source_directory') or repo/'production/attempt4/owner/core')
    if owner_source.resolve()!=owner_source or not owner_source.is_relative_to(repo):
        raise ValueError('physical_preserved_owner_source_required')
    add(binding['binary'],'owner/bin/opencode','owner',expected=binding['binary_sha256'],executable=True)
    add(binding['helper'],'owner/owner-helper.js','owner',expected=binding['helper_sha256'])
    add(binding['executable'],'owner/bin/bun','owner',expected=binding['executable_sha256'],executable=True)
    add(repo/'production/attempt4/owner/owner-epoch-v2.patch','owner/owner-epoch-v2.patch','owner',expected=binding['patch_sha256'])
    add(binding_path,'owner/source-binding.json','owner',role='provenance')
    for name,digest in binding['files'].items():
        add(owner_source/name,Path('owner/source')/name,'owner',expected=digest,role='maintained_patch_source')
    for name,digest in binding.get('latest_upstream_capability_files',{}).items():
        add(owner_source/name,Path('owner/source')/name,'owner',expected=digest,role='preserved_upstream_capability_source')
    for p in sorted((repo/'production/attempt4/owner').glob('*.py')):
        add(p,p.relative_to(repo),'owner',role='qualification_or_recovery_tool')
    for name in ('owner-helper.ts','owner-helper.test.ts'):
        p=repo/'production/attempt4/owner'/name;add(p,p.relative_to(repo),'owner',role='qualification_source')
    component_bindings.append({'component':'owner','historical_receipt':str(binding_path.relative_to(repo)),
        'reusable_if_equal':['binary_sha256','helper_sha256','executable_sha256','patch_sha256','files'],
        'reader_sha256':'NOT_REUSED; engmem current reader requires final integrated source fence'})

    oci=json.loads(oci_receipt.read_text())
    for component,image in IMAGES.items():
        entry=oci.get('artifacts',{}).get(component,{})
        if entry.get('image_sha256')!=image:
            issues.append({'component':component,'reason':'OCI_IMAGE_PIN_MISMATCH'});continue
        add(entry['source'],'images/'+component+'.tar',component,expected=entry['sha256'],role='pinned_OCI_archive')
    add(oci_receipt,'images/export-receipt.json','hindsight',role='provenance')
    tree(repo/'deployment/hindsight/models/multilingual-e5-small',
         'models/multilingual-e5-small','hindsight')
    for name in ('Dockerfile','source-manifest.json','reflect-context-budget.json'):
        p=repo/'production/attempt4/hindsight'/name;add(p,p.relative_to(repo),'hindsight',role='overlay_provenance')
    tree(repo/'production/attempt4/hindsight/overlay','production/attempt4/hindsight/overlay','hindsight',role='overlay_provenance')
    tree(repo/'production/attempt4/hindsight/fixtures','production/attempt4/hindsight/fixtures','hindsight',role='qualification_or_recovery_tool')
    for p in sorted((repo/'production/attempt4/hindsight').glob('*.py')):
        add(p,p.relative_to(repo),'hindsight',role='qualification_or_recovery_tool')

    # Parse only the selected tokenizer object; gate credentials and the rest
    # of this private candidate configuration never enter the plan/output.
    gate=json.loads((repo/'production/attempt4/model/private/gate-config.json').read_text())
    counter=gate['llm_gate']['tokenizer'];counter_targets={}
    source_root=Path(counter['source_root']);tokenizer_root=Path(counter['tokenizer_dir'])
    for name,digest in counter['files'].items():
        p=Path(name)
        if p.is_relative_to(source_root):target=Path('tokenizers/qwen-native/Strata')/p.relative_to(source_root)
        elif p.is_relative_to(tokenizer_root):target=Path('tokenizers/qwen-native/tokenizer')/p.relative_to(tokenizer_root)
        else:raise ValueError('unexpected_native_counter_source')
        counter_targets[name]=str(target);add(p,target,'tokenizer',expected=digest)
    add(repo/'production/attempt4/evidence/tokenizer-live-identity.json',
        'tokenizers/qwen-native/qualified-identity.json','tokenizer',role='provenance')
    capture=json.loads((repo/'production/attempt4/coordinator/private/config.json').read_text())
    opencode=Path(capture['opencode']['tokenizer_config']).expanduser()
    host=json.loads(re.sub(r'(?m)^\s*//.*$','',opencode.read_text()))
    families=(host.get('tokenizer') or {}).get('families') or {}
    for family,spec in families.items():
        if not re.fullmatch('[A-Za-z0-9_.-]+',family):raise ValueError('unsafe_tokenizer_family')
        add(Path(spec['path']).expanduser(),'tokenizers/frame/'+family+'.json','tokenizer',expected=spec.get('sha256'))
    if not families:issues.append({'component':'tokenizer','reason':'NO_NATIVE_FRAME_TOKENIZER_FAMILIES'})

    for p in sorted((repo/'production/attempt4/procedural').iterdir()):
        if p.is_file() and p.suffix in ('.py','.ts','.txt','.json'):
            add(p,p.relative_to(repo),'tencent_registry' if 'registry' in p.name or p.name=='package.json' else 'extractor',
                role='runtime' if p.name in ('custom_runner.py','extractor-contract.txt','registry_server.ts','package.json')
                     else 'qualification_or_recovery_tool')
    pins=repo/'production/attempt2/procedural/source-pins.json'
    add(pins,'extractor/vendor-pins.json','extractor',role='comparison_provenance_no_vendor_workspace')
    tree(repo/'production/tools','production/tools','configs',role='operator_recovery_tools',suffixes={'.py'})
    tree(repo/'production/attempt4/deployment','production/attempt4/deployment','configs',
         role='qualification_or_recovery_tool',suffixes={'.py'})
    for name in ('owner_handoff.mjs','sdk-pin.json'):
        add(repo/'production/attempt4/deployment'/name,Path('production/attempt4/deployment')/name,
            'configs',role='owner_lifecycle_runtime')
    for name in ('host-discovery.test.mjs','owner-ordinary-pty.test.mjs'):
        relative=Path('production/attempt4/deployment/supervisor-qualification')/name
        add(repo/relative,relative,'owner',role='qualified_sdk_artifact_fixture_test')
    if supervisor_package:
        tree(Path(supervisor_package),'plugins/supervisor','owner',role='qualified_supervisor_runtime')
        # Dependencies are separately materialized ordinary files; qualification
        # symlinks and arbitrary mutable installed packages are never copied.
        tree(Path(supervisor_package)/'node_modules','plugins/supervisor/node_modules','owner',
             role='unchanged_supervisor_dependency_runtime')
    for p in sorted((repo/'production/systemd').iterdir()):
        if p.is_file():add(p,p.relative_to(repo),'services',role='service_template')
    # Existing root-suite fixtures import src.*. These modules are test support,
    # never the maintained production implementation or an admission source.
    tree(repo/'src','src','engmem',role='legacy_component_test_support',suffixes={'.py'})
    add(repo/'adapter/server.mjs','adapter/server.mjs','adapter',
        role='legacy_component_test_support_not_production_plugin')
    tree(Path.home()/'.local/share/engineering-memory/node/node_modules/typescript',
         'dependencies/node/typescript','code_provider')

    for name,target,component in (
        ('memory.template.json','config/memory.template.json','configs'),
        ('hindsight-compose.template.json','config/hindsight-compose.template.json','hindsight'),
        ('registry.template.json','config/registry.template.json','tencent_registry'),
        ('hindsight-api-policy.env','config/hindsight-api-policy.env','hindsight'),
        ('python-runtime-inventory.json','dependencies/python-runtime-inventory.json','configs'),
    ):add(templates/name,target,component,role='REQUIRES_ROOT_REVIEW_NO_CREDENTIAL_VALUES')

    receipt_inventory=[]
    for path in receipts:
        path=path.absolute();path.relative_to(repo)
        if path.is_symlink() or not path.is_file():raise ValueError('ordinary_qualification_receipt_required')
        receipt_inventory.append({'path':str(path.relative_to(repo)),'sha256':sha(path),
                                  'quality_status':'ROOT_MUST_REVIEW_FINAL_GATE_STATUS'})
    code_freeze=repo/'production/attempt4/code/source-freeze.json'
    code=json.loads(code_freeze.read_text())
    changed=[name for name,digest in code['files'].items() if sha(repo/name)!=digest]
    component_bindings.append({'component':'code_provider','historical_receipt':str(code_freeze.relative_to(repo)),
        'changed_pinned_files':changed,'reuse':'BYTE_IDENTITY_ONLY; actual required-checkout receipts still required'})
    if changed:issues.append({'component':'code_provider','reason':'HISTORICAL_CODE_SOURCE_CHANGED','paths':changed})

    return {
        'schema':'engineering-memory-release-plan/1','status':'PACKAGE_PLAN_ONLY_NOT_BUILD_INPUT',
        'source_gates_pass':False,'required_qualified_components':list(COMPONENTS),
        'automatically_copied_by_release_tool':['engmem/** excluding __pycache__','plugin/** excluding node_modules/test','tests/** excluding __pycache__'],
        'packages':packages,'qualification_receipt_candidates':receipt_inventory,
        'historical_component_reuse':component_bindings,'unresolved_inventory':issues,
        'native_counter_relocation':{'identity':counter['identity'],'file_target_map':counter_targets,
            'source_root_target':'tokenizers/qwen-native/Strata','tokenizer_dir_target':'tokenizers/qwen-native/tokenizer',
            'current_external_python':counter['python'],'qualification':'actual no-model prompt counts after relocation required'},
        'required_runtime_resolution':[
            'Existing memory venv provides tokenizers/Jedi; inventory interpreter, site-package versions and hashes; qualify exact installed runtime. No wholesale SDK venv copy.',
            'Native counter imports jinja2/markupsafe/regex and optional jsonschema/referencing. Package only required ordinary CPU dependencies or retain an independently pinned runtime; never import the serving process/GPU.',
            'CodeProvider.TS_MODULE names ~/.local/share/engineering-memory/node/node_modules/typescript. Its maintained runtime must resolve to the packaged immutable dependency and match actual TS/JS tests.',
            'production/tools/procedural_draft.py is the bounded production custom driver. Its exact driver/runner/contract hashes and actual current-epoch invocation must match the final receipt. It writes only validated proposal files; nomination/holdout validation/registry publication remain separate explicit operations. run_bakeoff.py and external SDK runners remain qualification-only.',
            'Tencent image already contains its qualified SDK/Node dependencies. Mount only registry_server.ts and package.json, independent private DB/resources/config/key; no qualification helpers in registry service.',
            'Current target/service templates cover Hindsight/gate/capture/deliver/bridge/backup. Registry template pins node/tsx entrypoint and private mounts/limits plus exact relay config schema; render fresh production container identity and provide independently owned service lifecycle before all-mode canary.',
            'Hindsight compose must use the exact three packaged OCI pins and offline ONNX directory; mutable credentials/job DB/PG data live outside the release. Preserve bounded retain/consolidation/reflect parameters.',
            'Root tests write fixture state beneath repository paths and one old fixture uses a fixed audit root. --stage-artifact-tests makes an exact manifest-verified source/tool copy outside the immutable root and emits bwrap argv binding that copy to the legacy root only inside an isolated network/PID namespace. Run those actual commands and verify original artifact plus copied source hashes again; staging alone is NOT_TESTED.',
        ],
        'runtime_commands':{
            'owner':'<release>/owner/bin/opencode; actual production owner hash/DB identity must be refreshed',
            'owner_reader':'<release>/owner/bin/bun <release>/owner/owner-helper.js <private owner snapshot request>',
            'capture':'<qualified memory python> -B -m engmem.cli --config <private production config> capture',
            'gate':'<qualified memory python> -B -m engmem.cli --config <private production config> gate',
            'deliver':'<qualified memory python> -B -m engmem.cli --config <private production config> deliver',
            'bridge':'<qualified memory python> -B -m engmem.cli --config <private production config> bridge',
            'backup':'<qualified memory python> -B -m engmem.backup; trusted epoch resolves packaged production/tools/full_snapshot.py',
            'registry':'qualified Tencent OCI node --import tsx /scripts/registry_server.ts; only exact two script mounts',
            'relay':'packaged production/tools/registry_relay.py with fresh candidate/production container ID, image and IP binding',
            'procedural_draft':'<qualified memory python> -B <release>/production/tools/procedural_draft.py --config <private production config> --episode-id <current original canonical episode> --output <private state>/sop-drafts/<fresh output> --allow-model-calls; defaults to trusted PRODUCTION epoch, DRAFT_ONLY',
        },
        'excluded':['credentials/private env values','candidate owner/canonical/PG/SOP/job databases','qualification corpora/caches/model answers',
                    'full ReMe/Tencent/owner source workspaces','production model weights or Qwen provider-routing configuration'],
        'finalization':'Root completes final epoch integration/deletion/restore gates, reviews ordinary credential-free templates, commits clean source, creates reviewed engineering-memory-release-inputs/1 with exact receipt hashes, then builds/verifies rc7. This tool performs none of those actions.',
    }


def artifact_test_stage(repo,release,expected_manifest,workspace):
    """Prepare exact artifact tests; never execute tests or change an artifact."""
    release=Path(release).absolute();workspace=Path(workspace).absolute()
    if release.resolve()!=release or workspace.parent.resolve()!=workspace.parent or workspace.exists():
        raise ValueError('ordinary_release_and_fresh_physical_test_workspace_required')
    if workspace.is_relative_to(release) or release.is_relative_to(workspace):
        raise ValueError('test_workspace_must_be_outside_immutable_artifact')
    if not re.fullmatch('[a-f0-9]{64}',expected_manifest) or sha(release/'MANIFEST.json')!=expected_manifest:
        raise ValueError('reviewed_artifact_manifest_identity_required')
    verifier=repo/'production/tools/release.py'
    spec=importlib.util.spec_from_file_location('artifact_release_verifier',verifier)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    module.REL=release.parent
    with contextlib.redirect_stdout(io.StringIO()):valid=module.verify(release.name)
    if not valid:raise ValueError('immutable_artifact_failed_original_verifier')
    manifest=json.loads((release/'MANIFEST.json').read_text());files=manifest['files']
    prefixes=('engmem/','plugin/','adapter/','tests/','src/','production/tools/',
              'production/attempt4/deployment/','production/attempt4/owner/',
              'production/attempt4/hindsight/','production/attempt4/procedural/','config/')
    selected={name:digest for name,digest in files.items() if name.startswith(prefixes)
              or name=='dependencies/python-runtime-inventory.json'}
    for required in ('engmem/VERSION.json','plugin/server.mjs','plugin/server.test.mjs','tests/test_adapter.mjs','adapter/server.mjs',
                     'src/outbox/store.py','production/tools/release.py','production/tools/procedural_draft.py',
                     'production/attempt4/hindsight/test_gold_full_chain.py'):
        if required not in selected:raise ValueError('artifact_test_support_missing:'+required)
    inventory=release/'dependencies/python-runtime-inventory.json'
    runtimes=json.loads(inventory.read_text())['runtimes']
    memory_python=next(x['executable'] for x in runtimes if 'engineering-memory/venv/' in x['executable'])
    memory_runtime=next(x for x in runtimes if x['executable']==memory_python)
    if sha(memory_python)!=memory_runtime['executable_sha256']:
        raise ValueError('qualified_memory_interpreter_changed')
    if not shutil.which('bwrap') or not shutil.which('node'):raise ValueError('artifact_test_namespace_runtime_missing')
    typescript=release/'dependencies/node/typescript'
    if not (typescript/'package.json').is_file():raise ValueError('artifact_typescript_dependency_missing')
    workspace.mkdir(mode=0o700,parents=False)
    for name,digest in selected.items():
        source=release/name;target=workspace/name
        if not stat.S_ISREG(source.lstat().st_mode) or sha(source)!=digest:
            raise ValueError('artifact_file_changed_during_test_stage')
        target.parent.mkdir(mode=0o700,parents=True,exist_ok=True);shutil.copyfile(source,target);target.chmod(0o600)
        if sha(target)!=digest:raise ValueError('artifact_test_copy_hash_mismatch')
    # Fixed historical test paths resolve only within this mount namespace.
    # Host root is read-only, no host services/network/GPU devices are exposed.
    alias=Path('/home/frank/agent-memory-s-tier-20261007')
    supervisor=release/'plugins/supervisor'
    if not (supervisor/'server.js').is_file():raise ValueError('artifact_supervisor_dependency_missing')
    supervisor_alias=Path('production/attempt4/deployment/supervisor-package')
    (workspace/supervisor_alias).mkdir(mode=0o700)
    common=['bwrap','--ro-bind','/','/','--bind',str(workspace),str(alias),
        '--ro-bind',str(typescript),str(Path.home()/'.local/share/engineering-memory/node/node_modules/typescript'),
        '--ro-bind',str(supervisor),str(alias/supervisor_alias),
        '--unshare-pid','--unshare-net','--proc','/proc','--dev','/dev','--tmpfs','/tmp',
        '--new-session','--die-with-parent','--chdir',str(alias),
        '--setenv','PYTHONPATH',str(alias),'--setenv','PYTHONDONTWRITEBYTECODE','1']
    commands=[{'name':'engmem','argv':[*common,memory_python,'-B','-m','unittest','discover','-s','engmem/tests','-p','test_*.py']},
        {'name':'root','argv':[*common,memory_python,'-B','-m','unittest','discover','-s','tests','-p','test_*.py']},
        {'name':'gold_contracts','argv':[*common,memory_python,'-B','production/attempt4/hindsight/test_gold_full_chain.py']},
        {'name':'v2_adapter','argv':[*common,shutil.which('node'),'--test','plugin/server.test.mjs','tests/test_adapter.mjs']},
        {'name':'deployment','argv':[*common,memory_python,'-B','-m','unittest','discover','-s','production/attempt4/deployment','-p','test_*.py']},
        {'name':'supervisor_sdk','argv':[*common,shutil.which('node'),'--test',
            'production/attempt4/deployment/supervisor-qualification/host-discovery.test.mjs',
            'production/attempt4/deployment/supervisor-qualification/owner-ordinary-pty.test.mjs']}]
    if any(sha(workspace/name)!=digest for name,digest in selected.items()):
        raise ValueError('test_stage_source_changed_before_command_review')
    with contextlib.redirect_stdout(io.StringIO()):valid=module.verify(release.name)
    if not valid or sha(release/'MANIFEST.json')!=expected_manifest:raise ValueError('immutable_artifact_changed_after_stage')
    return {'schema':'engineering-memory-artifact-test-stage/1','status':'ARTIFACT_TEST_STAGE_PREPARED_NOT_TESTED',
        'tested_from_artifact':False,'model_calls':0,'production_mutation':'NONE','immutable_release':str(release),
        'manifest_sha256':expected_manifest,'workspace':str(workspace),'copy_file_count':len(selected),
        'source_files':selected,'commands':commands,
        'readonly_dependency_bindings':{
            str(typescript):{'target':str(Path.home()/'.local/share/engineering-memory/node/node_modules/typescript'),
                'manifest_files':{n:h for n,h in files.items() if n.startswith('dependencies/node/typescript/')}},
            str(supervisor):{'target':str(alias/supervisor_alias),
                'manifest_files':{n:h for n,h in files.items() if n.startswith('plugins/supervisor/')}}},
        'source_planner_test':'test_release_runtime_inventory is source-only; missing original build roots must be an explicit SKIP. Independently require final packaged manifest/runtime closure checks.',
        'after_actual_tests':'Require every command exit 0, compare every source_files hash in workspace, then rerun original release verify and expected manifest hash. Save all logs/receipts outside immutable root. Hindsight OCI hooks/real engine calls, owner T0 and production canary require their separate actual receipts.'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,default=ROOT)
    parser.add_argument('--oci-receipt',type=Path)
    parser.add_argument('--templates',type=Path)
    parser.add_argument('--qualification-receipt',type=Path,action='append',default=[])
    parser.add_argument('--owner-binding',type=Path)
    parser.add_argument('--supervisor-package',type=Path)
    parser.add_argument('--summary',action='store_true')
    parser.add_argument('--stage-artifact-tests',action='store_true')
    parser.add_argument('--release',type=Path)
    parser.add_argument('--expected-manifest-sha256')
    parser.add_argument('--workspace',type=Path)
    args=parser.parse_args();repo=args.repo.resolve()
    if args.stage_artifact_tests:
        if not all((args.release,args.expected_manifest_sha256,args.workspace)):
            parser.error('--stage-artifact-tests requires --release, --expected-manifest-sha256 and --workspace')
        result=artifact_test_stage(repo,args.release,args.expected_manifest_sha256,args.workspace)
        print(json.dumps(result,ensure_ascii=False,indent=2));return
    oci=args.oci_receipt or max((repo/'production/attempt4/artifacts').glob('oci-exports-*.json'),key=lambda p:p.stat().st_mtime)
    templates=args.templates or repo/'production/attempt4/deployment/templates'
    result=plan(repo,oci,templates,args.qualification_receipt,owner_binding=args.owner_binding,
                supervisor_package=args.supervisor_package)
    if args.summary:
        result={'package_count':len(result['packages']),'package_bytes':sum(p['bytes'] for p in result['packages']),
                **{k:result[k] for k in ('schema','status','source_gates_pass','required_qualified_components',
                                        'unresolved_inventory','historical_component_reuse')}}
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
