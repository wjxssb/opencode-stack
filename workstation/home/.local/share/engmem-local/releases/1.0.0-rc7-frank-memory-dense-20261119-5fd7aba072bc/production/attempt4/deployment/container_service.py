"""Identity-bound lifecycle of pre-provisioned qualified memory containers.

prepare/check read metadata only. start/stop require --execute and operate on a
full immutable container ID, never a name, compose project, volume or image tag.
No creation, deletion, model call or accounting reset is provided.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time

KINDS={'hindsight-pg','hindsight-api','tencent-registry'}


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1<<20),b''):h.update(block)
    return h.hexdigest()


def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def host_digest(host):
    # Docker reports OomKillDisable=false for a created container and null after
    # its first start; both mean the OOM killer stays enabled.
    host=dict(host)
    if host.get('OomKillDisable') is None:host['OomKillDisable']=False
    return digest(host)


def ordinary(path):
    p=Path(path).absolute()
    if p.resolve()!=p or not stat.S_ISREG(p.lstat().st_mode):raise ValueError('physical_control_file_required')
    return p


def tree(path):
    root=Path(path).absolute()
    if root.resolve()!=root or not root.is_dir():raise ValueError('physical_immutable_tree_required')
    files={}
    for p in root.rglob('*'):
        if p.is_symlink() or not (p.is_dir() or p.is_file()):raise ValueError('ordinary_immutable_tree_required')
        if p.is_file():files[str(p.relative_to(root))]=sha(p)
        if len(files)>10000:raise ValueError('immutable_tree_inventory_budget')
    return files


def docker(args):
    p=subprocess.run(['/usr/bin/docker',*args],capture_output=True,text=True,timeout=40)
    if p.returncode:raise RuntimeError('owned_container_lifecycle_command_failed')
    return p.stdout


def inspect(cid):return json.loads(docker(['inspect',cid]))[0]


def inspect_network(name):return json.loads(docker(['network','inspect',name]))[0]


def descriptor(observed,spec):
    """Capture exact operational identity; no credential values leave memory."""
    if spec['kind'] not in KINDS or not spec.get('owner_labels'):raise ValueError('explicit_component_owner_required')
    if not re.fullmatch('[a-f0-9]{64}',observed['Id']) or not re.fullmatch('sha256:[a-f0-9]{64}',observed['Image']):raise ValueError('full_container_image_identity_required')
    image=observed['Config']['Image']
    if not (image==observed['Image'] or re.fullmatch(r'[^\s]+@sha256:[a-f0-9]{64}',image)):
        raise ValueError('immutable_image_reference_required')
    labels=observed['Config'].get('Labels') or {}
    if any(not k.startswith('engmem.') or labels.get(k)!=v for k,v in spec['owner_labels'].items()):raise ValueError('component_owner_label_mismatch')
    host=observed['HostConfig']
    if host['RestartPolicy']['Name'] not in ('','no'):raise ValueError('single_managed_restart_owner_required')
    ports=host.get('PortBindings') or {}
    if any(p.get('HostIp')!='127.0.0.1' for values in ports.values() for p in (values or [])):
        raise ValueError('memory_loopback_or_no_ports_required')
    mounts=[]
    for m in observed['Mounts']:
        if m['Type']!='bind' or Path(m['Source']).resolve()!=Path(m['Source']):raise ValueError('physical_explicit_bind_mount_required')
        mounts.append({k:m[k] for k in ['Type','Source','Destination','RW']})
    networks={n:{'network_id':v['NetworkID'],'ip_address':v['IPAddress'],'static_ip':(v.get('IPAMConfig') or {}).get('IPv4Address')}
              for n,v in observed['NetworkSettings']['Networks'].items()}
    if not networks or 'host' in networks or 'bridge' in networks:raise ValueError('explicit_memory_network_required')
    for name,n in networks.items():
        # Docker create may leave NetworkID/IPAddress empty until first start.
        # Bind the actual existing internal network and the requested static IP,
        # then re-inspect that generation on every future lifecycle operation.
        if not n['network_id'] or spec.get('inspect_networks'):
            actual=inspect_network(name)
            if not actual.get('Internal') or not re.fullmatch('[a-f0-9]{64}',actual['Id']) or not n['static_ip']:
                raise ValueError('actual_internal_static_network_required')
            if n['network_id'] and n['network_id']!=actual['Id']:raise ValueError('actual_network_identity_mismatch')
            n.update(network_id=actual['Id'],ip_address=n['static_ip'],inspect_network=True)
    inputs={str(ordinary(p)):sha(p) for p in spec.get('private_inputs',[])}
    trees={str(Path(p).absolute()):tree(p) for p in spec.get('immutable_trees',[])}
    for m in mounts:
        source=Path(m['Source'])
        if not m['RW'] and not ((source.is_file() and str(source) in inputs) or (source.is_dir() and str(source) in trees)):
            raise ValueError('readonly_mount_artifact_inventory_required')
    ordinary(spec['job_ledger_path'])
    return {'schema':'engineering-memory-owned-container/1','kind':spec['kind'],'container_id':observed['Id'],
        'name':observed['Name'],'image_id':observed['Image'],'image_ref':image,'owner_labels':spec['owner_labels'],
        'config_sha256':digest(observed['Config']),'host_config_sha256':host_digest(host),'mounts':sorted(mounts,key=lambda m:m['Destination']),
        'networks':networks,'private_input_sha256':inputs,'immutable_trees':trees,'job_ledger_path':str(ordinary(spec['job_ledger_path'])),
        'observation_running':observed['State']['Running'],'model_calls':0,'qualification_status':'REQUIRES_BOUND_RELEASE_RECEIPTS'}


def verify(observed,expected):
    if (observed['Id']!=expected['container_id'] or observed['Name']!=expected['name'] or observed['Image']!=expected['image_id']
        or digest(observed['Config'])!=expected['config_sha256'] or host_digest(observed['HostConfig'])!=expected['host_config_sha256']):
        raise ValueError('container_identity_or_configuration_changed')
    mounts=sorted([{k:m[k] for k in ['Type','Source','Destination','RW']} for m in observed['Mounts']],key=lambda m:m['Destination'])
    if mounts!=expected['mounts']:raise ValueError('container_mount_binding_changed')
    for m in mounts:
        if Path(m['Source']).resolve()!=Path(m['Source']):raise ValueError('container_mount_alias_rejected')
    actual=observed['NetworkSettings']['Networks']
    if set(actual)!=set(expected['networks']):raise ValueError('container_network_binding_changed')
    for name,v in expected['networks'].items():
        n=actual[name]
        if v.get('inspect_network'):
            network=inspect_network(name)
            if network['Id']!=v['network_id'] or not network.get('Internal'):raise ValueError('container_network_generation_changed')
        observed_id=n['NetworkID']
        if (observed_id!=v['network_id'] and (observed_id or observed['State']['Running'] or not v.get('inspect_network'))) or (n.get('IPAMConfig') or {}).get('IPv4Address')!=v['static_ip']:
            raise ValueError('container_network_generation_changed')
        if observed['State']['Running'] and n['IPAddress']!=v['ip_address']:
            raise ValueError('container_relay_address_changed')
    for p,h in expected['private_input_sha256'].items():
        if sha(ordinary(p))!=h:raise ValueError('component_private_input_changed')
    for p,files in expected['immutable_trees'].items():
        if tree(p)!=files:raise ValueError('component_immutable_tree_changed')


def quiescent(path):
    path=ordinary(path)
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
        db.execute('BEGIN')
        active=db.execute("SELECT count(*) FROM jobs WHERE status='ACTIVE'").fetchone()[0]
        inflight=db.execute("SELECT count(*) FROM calls WHERE status IN ('RESERVED','DISPATCHED')").fetchone()[0]
    if active or inflight:raise ValueError('existing_jobs_must_be_quiescent')


def action(path,expected_sha,operation,execute=False):
    p=ordinary(path)
    if p.stat().st_mode&0o077 or sha(p)!=expected_sha:raise ValueError('private_pinned_descriptor_required')
    d=json.loads(p.read_text())
    if d.get('schema')!='engineering-memory-owned-container/1' or d.get('kind') not in KINDS:raise ValueError('owned_component_descriptor_required')
    live=inspect(d['container_id']);verify(live,d)
    if operation not in ('check','start','stop'):raise ValueError('lifecycle_operation_invalid')
    changed=False
    if operation!='check':
        quiescent(d['job_ledger_path'])
        if execute:
            # Refresh the same immutable identity immediately before mutation.
            verify(inspect(d['container_id']),d)
            if operation=='start' and not live['State']['Running']:docker(['start',d['container_id']]);changed=True
            if operation=='stop' and live['State']['Running']:docker(['stop','--time','30',d['container_id']]);changed=True
    final=inspect(d['container_id']);verify(final,d)
    if execute and operation!='check' and final['State']['Running']!=(operation=='start'):
        raise ValueError('owned_container_state_transition_not_proven')
    return {'status':'PASS_IDENTITY_BOUND_LIFECYCLE' if operation=='check' or execute else 'PREPARED_ONLY',
        'kind':d['kind'],'container_id':d['container_id'],'image_id':d['image_id'],'running':final['State']['Running'],
        'changed':changed,'operation':operation,'model_calls':0,'removal_performed':False}


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('operation',choices=['prepare','check','start','stop'])
    p.add_argument('--descriptor',required=True);p.add_argument('--expected-sha256');p.add_argument('--spec');p.add_argument('--execute',action='store_true')
    a=p.parse_args()
    try:
        os.umask(0o077)
        if a.operation=='prepare':
            spec=json.loads(ordinary(a.spec).read_text());d=descriptor(inspect(spec['container']),spec);out=Path(a.descriptor).absolute()
            if out.parent.resolve()!=out.parent:raise ValueError('physical_descriptor_parent_required')
            with open(os.open(out,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:json.dump(d,f,indent=2);f.flush();os.fsync(f.fileno())
            result={'status':'OBSERVED_NOT_QUALIFIED','descriptor':str(out),'descriptor_sha256':sha(out),'model_calls':0}
        else:result=action(a.descriptor,a.expected_sha256,a.operation,a.execute)
        print(json.dumps(result))
    except Exception as exc:print(json.dumps({'status':'FAIL_OWNED_LIFECYCLE','error_type':type(exc).__name__}));raise SystemExit(1)
