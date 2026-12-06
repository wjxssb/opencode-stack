"""Strict operator bootstrap for immutable memory workers and recovery commands.

Run with the selected memory Python's -I -S -B flags. No site startup code runs
before both external CPU environments and the entire immutable release pass.
Only the verified packaged TypeScript is bound; the product remains unchanged.
"""
import argparse
import contextlib
import hashlib
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import time


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1<<20),b''):h.update(block)
    return h.hexdigest()


def ordinary(path):
    p=Path(path).absolute()
    if p.resolve()!=p or not stat.S_ISREG(p.lstat().st_mode):raise ValueError('physical_runtime_file_required')
    return p


def bind(release,manifest_sha256,memory_python,counter_python):
    """Validate before importing product/dependencies; return pinned provider."""
    root=Path(release).absolute();manifest=ordinary(root/'MANIFEST.json')
    if root.resolve()!=root or sha(manifest)!=manifest_sha256:raise ValueError('exact_runtime_manifest_required')
    m=json.loads(manifest.read_text())
    if not m['version'].startswith('1.0.0-rc7-'):raise ValueError('qualified_rc7_runtime_required')
    own='production/attempt4/deployment/runtime_launch.py';verifier='production/tools/release.py'
    for relative in (own,verifier):
        if sha(ordinary(root/relative))!=m['files'].get(relative):raise ValueError('pinned_runtime_bootstrap_required')
    if Path(__file__).absolute()!=root/own:raise ValueError('bootstrap_must_execute_from_selected_release')
    # The real verifier streams hashes in 1 MiB blocks, including OCI archives.
    spec=importlib.util.spec_from_file_location('_immutable_runtime_verifier',root/verifier)
    tool=importlib.util.module_from_spec(spec);spec.loader.exec_module(tool);tool.REL=root.parent
    with contextlib.redirect_stdout(io.StringIO()):valid=tool.verify(root.name)
    if not valid or sha(manifest)!=manifest_sha256:raise ValueError('immutable_runtime_changed')
    if any(name=='engmem' or name.startswith('engmem.') for name in sys.modules):raise ValueError('product_imported_before_runtime_binding')
    sys.path.insert(0,str(root));sys.path.insert(0,str(root/'production/attempt4/deployment'))
    prepare=importlib.import_module('prepare_production')
    inventory=json.loads((root/'dependencies/python-runtime-inventory.json').read_text())
    memory=prepare.runtime_environment(inventory,memory_python,('tokenizers','jedi','parso'))
    prepare.runtime_environment(inventory,counter_python,('jinja2','MarkupSafe','regex'))
    if Path(sys.executable).absolute()!=Path(memory_python).absolute():raise ValueError('selected_memory_interpreter_required')
    for value in memory['site_package_roots']:
        if value not in sys.path:sys.path.append(value)
    typescript=root/'dependencies/node/typescript'
    if not (typescript/'package.json').is_file() or not (typescript/'lib/typescript.js').is_file():raise ValueError('packaged_typescript_required')
    provider=importlib.import_module('engmem.code.provider')
    if Path(provider.__file__).resolve()!=root/'engmem/code/provider.py':raise ValueError('pinned_product_import_required')
    provider.TS_MODULE=str(typescript)
    if provider.TS_MODULE!=str(typescript):raise ValueError('packaged_typescript_binding_failed')
    return root,m,provider


def code_check(provider,root,state,output):
    """Read-only source query; output/cache are explicit private operator paths."""
    from engmem.scope import resolve
    scope=resolve('frank@local',str(Path(root).resolve()))
    cfg={'account_id':'frank@local','state_dir':str(Path(state).absolute()),'code':{'enabled':True,'max_files':6000}}
    p=provider.CodeProvider(cfg);started=time.monotonic()
    try:rows=p.context(str(Path(root).resolve()),'`generateID` definition and callers',budget_s=25,scope=scope)
    finally:p.close()
    match=next((item for item,sources in rows if item.get('freshness')=='current'
                and (item.get('definition') or {}).get('file')=='packages/core/src/id/id.ts' and sources),None)
    result={'status':'PASS' if match else 'FAIL','kind':'PACKAGED_TYPESCRIPT_NATIVE_SOURCE_QUERY',
        'typescript':provider.TS_MODULE,'max_files':6000,'deadline_seconds':25,
        'elapsed_ms':round((time.monotonic()-started)*1000,2),'result':rows,'model_calls':0,'production_writes':False}
    out=Path(output).absolute()
    if out.parent.resolve()!=out.parent or out.exists():raise ValueError('fresh_physical_private_query_receipt_required')
    with open(os.open(out,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:f.write(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k!='result'}))
    return 0 if match else 1


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('--release',required=True);p.add_argument('--manifest-sha256',required=True)
    p.add_argument('--counter-python',required=True);p.add_argument('--entry',choices=('cli','backup','code-check'),default='cli')
    p.add_argument('--code-root');p.add_argument('--state');p.add_argument('--output');p.add_argument('arguments',nargs=argparse.REMAINDER)
    a=p.parse_args(argv)
    if not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode:raise ValueError('isolated_no_site_no_bytecode_launch_required')
    root,m,provider=bind(a.release,a.manifest_sha256,sys.executable,a.counter_python)
    args=a.arguments[1:] if a.arguments[:1]==['--'] else a.arguments
    if a.entry=='code-check':
        if not all((a.code_root,a.state,a.output)) or args:raise ValueError('explicit_readonly_code_probe_paths_required')
        return code_check(provider,a.code_root,a.state,a.output)
    if a.entry=='backup':
        if args:raise ValueError('backup_accepts_environment_config_only')
        import engmem.backup
        return engmem.backup.main()
    import engmem.cli
    # Both normal and separate gate configurations must name the same reviewed
    # native counter interpreter. No configuration may silently change it.
    cli=argparse.ArgumentParser(add_help=False);cli.add_argument('--config',required=True)
    config_args,_=cli.parse_known_args(args)
    cfg=importlib.import_module('engmem.config').load(config_args.config)
    check_counter_binding(cfg['llm_gate'],a.counter_python)
    return engmem.cli.main(args)


def check_counter_binding(gate,counter_python):
    """Every native counter a gate configuration names is the reviewed counter interpreter."""
    if gate.get('backend_kind') in ('cloud-openai','routed'):
        # A hosted backend's gate estimates with its pinned tokenizer file; a routed base (no backend of its own,
        # 2026-10-21) has none: the native counter is unused at the base either way.
        if 'python' in (gate.get('tokenizer') or {}):raise ValueError('counter_configuration_binding_changed')
    elif (gate.get('tokenizer') or {}).get('python')!=counter_python:raise ValueError('counter_configuration_binding_changed')
    # A selectable local model counts with the same reviewed native counter interpreter.
    for choice in (gate.get('selection') or {}).get('choices',{}).values():
        if choice.get('kind')=='local' and choice['tokenizer'].get('python')!=counter_python:
            raise ValueError('counter_configuration_binding_changed')


if __name__=='__main__':
    try:raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({'status':'FAIL_IMMUTABLE_RUNTIME_STARTUP','error_type':type(exc).__name__,'reason':str(exc),'model_calls':0}),file=sys.stderr)
        raise SystemExit(1)
