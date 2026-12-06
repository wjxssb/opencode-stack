"""Render complete owned lifecycle units into a fresh review directory only.

No systemctl, install, production file writes or service actions. Unit commands
bind immutable release, interpreter, descriptors and exact production config.
"""
import argparse
import json
import os
from pathlib import Path
import re
import container_service as C


def safe_path(value,interpreter=False):
    p=Path(value).absolute()
    physical=(p.parent.resolve()==p.parent and p.exists() and p.is_file()) if interpreter else p.resolve()==p
    if not physical or not re.fullmatch(r'[A-Za-z0-9_./@+-]+',str(p)):raise ValueError('physical_simple_systemd_path_required')
    return str(p)


def render(spec):
    release=safe_path(spec['release']);manifest=Path(release)/'MANIFEST.json'
    if C.sha(manifest)!=spec['artifact_manifest_sha256']:raise ValueError('pinned_release_required')
    m=json.loads(manifest.read_text())
    if not m['version'].startswith('1.0.0-rc7-'):raise ValueError('rc7_required')
    # A venv's interpreter is normally a leaf symlink. Preserve that selected
    # venv while pinning its real executable bytes and physical parent.
    python=safe_path(spec['python'],interpreter=True)
    if C.sha(python)!=spec['python_sha256']:raise ValueError('pinned_interpreter_required')
    script='production/attempt4/deployment/container_service.py';registry_script='production/tools/registry_relay.py'
    launcher='production/attempt4/deployment/runtime_launch.py'
    for name in (script,registry_script,'production/tools/full_snapshot.py',launcher,'production/tools/release.py','dependencies/python-runtime-inventory.json','dependencies/node/typescript/package.json','dependencies/node/typescript/lib/typescript.js'):
        if C.sha(Path(release)/name)!=m['files'].get(name):raise ValueError('packaged_lifecycle_tool_required')
    counter=safe_path(spec['counter_python'],interpreter=True)
    bootstrap=f'{python} -I -S -B {release}/{launcher} --release {release} --manifest-sha256 {spec["artifact_manifest_sha256"]} --counter-python {counter}'
    config=safe_path(spec['config']);gate_config=safe_path(spec['gate_config']);backup_config=safe_path(spec['full_recovery_config']);registry_config=safe_path(spec['registry_relay_config'])
    for name in (config,gate_config,backup_config,registry_config):C.ordinary(name)
    env=f'Environment=PYTHONPATH={release}\nEnvironment=PYTHONDONTWRITEBYTECODE=1\nEnvironment=PYTHONUNBUFFERED=1\nEnvironment=ENGMEM_CONFIG={config}\n'
    common='NoNewPrivileges=yes\nPrivateTmp=yes\nOOMScoreAdjust=500\nNice=5\nMemorySwapMax=0\n'
    units={};unit_names={'hindsight-pg':'engineering-memory-postgres','hindsight-api':'engineering-memory-hindsight','tencent-registry':'engineering-memory-tencent-registry'}
    for kind,unit in unit_names.items():
        binding=spec['descriptors'][kind];p=safe_path(binding['path'])
        if C.sha(C.ordinary(p))!=binding['sha256']:raise ValueError('pinned_component_descriptor_required')
        descriptor=json.loads(Path(p).read_text())
        if descriptor['kind']!=kind:raise ValueError('component_descriptor_kind_mismatch')
        command=f'{python} -B {release}/{script}';arguments=f'--descriptor {p} --expected-sha256 {binding["sha256"]}'
        # A gate restart must not stop the API container and abort its in-flight jobs.
        deps='After=engineering-memory-postgres.service engineering-memory-llm-gate.service\nRequires=engineering-memory-postgres.service\nWants=engineering-memory-llm-gate.service\n' if kind=='hindsight-api' else ''
        units[unit+'.service']=f'[Unit]\nDescription=Engineering memory: exact owned {kind}\nPartOf=engineering-memory.target\n{deps}\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart={command} start {arguments} --execute\nExecStop={command} stop {arguments} --execute\nTimeoutStartSec=60\nTimeoutStopSec=60\nRestart=no\n{common}\n[Install]\nWantedBy=engineering-memory.target\n'
    def worker(name,command,memory,deps=''):
        units[name+'.service']=f'[Unit]\nDescription=Engineering memory: {name}\nPartOf=engineering-memory.target\n{deps}\n[Service]\nExecStart={command}\n{env}Restart=on-failure\nRestartSec=10\nMemoryMax={memory}M\n{common}\n[Install]\nWantedBy=engineering-memory.target\n'
    # Each request runs the CPU token counter in this cgroup: measured 194 MB peak
    # for a 44k-token prompt over a 17 MB idle gate (160 MiB was OOM-killed).
    worker('engineering-memory-llm-gate',f'{bootstrap} -- --config {gate_config} gate',512)
    worker('engineering-memory-hindsight-relay',f'{bootstrap} -- --config {config} relay',100,
           'After=engineering-memory-hindsight.service\nRequires=engineering-memory-hindsight.service\n')
    worker('engineering-memory-tencent-relay',f'{python} -B {release}/{registry_script} --config {registry_config}',100,
           'After=engineering-memory-tencent-registry.service\nRequires=engineering-memory-tencent-registry.service\n')
    worker('engineering-memory-capture',f'{bootstrap} -- --config {config} capture',700)
    worker('engineering-memory-deliver',f'{bootstrap} -- --config {config} deliver',700,
           'After=engineering-memory-capture.service engineering-memory-hindsight-relay.service engineering-memory-llm-gate.service\nRequires=engineering-memory-hindsight-relay.service engineering-memory-llm-gate.service\n')
    # Bridge (~470 MB with pinned tokenizers) plus its persistent tsgraph.mjs helper
    # (768 MB V8 heap bound) and concurrent owner snapshots of long sessions (~130 MB
    # each for a 10 MB journal); 1536M was OOM-killed with two active sessions.
    worker('engineering-memory-bridge',f'{bootstrap} -- --config {config} bridge',3072,
           'After=engineering-memory-hindsight-relay.service engineering-memory-tencent-relay.service\n')
    units['engineering-memory-backup.service']=f'[Unit]\nDescription=Engineering memory: qualified full private recovery snapshot\n\n[Service]\nType=oneshot\nExecStart={bootstrap} --entry backup\n{env}Environment=ENGMEM_CONFIG={backup_config}\nRestart=no\nMemoryMax=400M\n{common}'
    units['engineering-memory-backup.timer']='[Unit]\nDescription=Engineering memory: nightly full recovery snapshot\n\n[Timer]\nOnCalendar=*-*-* 03:30:00\nPersistent=true\nUnit=engineering-memory-backup.service\n\n[Install]\nWantedBy=engineering-memory.target\n'
    services=' '.join(n for n in units if n!='engineering-memory-backup.service')
    units['engineering-memory.target']=f'[Unit]\nDescription=Qualified engineering-memory production lifecycle\nWants={services}\n\n[Install]\nWantedBy=default.target\n'
    return units


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--spec',required=True);p.add_argument('--output',required=True);a=p.parse_args()
    try:
        os.umask(0o077);spec=json.loads(C.ordinary(a.spec).read_text());units=render(spec);out=Path(a.output).absolute()
        if out.exists() or out.parent.resolve()!=out.parent:raise ValueError('fresh_physical_review_directory_required')
        out.mkdir(mode=0o700)
        for name,content in units.items():
            with open(os.open(out/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:f.write(content)
        print(json.dumps({'status':'RENDERED_NOT_INSTALLED','directory':str(out),'units':len(units),'model_calls':0}))
    except Exception as exc:print(json.dumps({'status':'FAIL_UNIT_PREPARATION','error_type':type(exc).__name__}));raise SystemExit(1)
