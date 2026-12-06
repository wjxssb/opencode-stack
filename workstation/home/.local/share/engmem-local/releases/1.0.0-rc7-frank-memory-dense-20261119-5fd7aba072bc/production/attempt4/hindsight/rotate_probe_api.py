"""Explicitly authorized, exact-candidate-only iteration change and relay rebind.

Does not call a model. Refuses any active/unknown job, a changed relay process,
container/image mismatch, or any compose path outside this attempt.
"""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.request
import uuid

ROOT=Path(__file__).resolve().parents[3];sys.path.insert(0,str(ROOT))
from engmem.job_budget import JobLedger
BASE=Path(__file__).resolve().parent
PRIVATE=ROOT/'production/attempt4/model/private'


def inspect(ident):return json.loads(subprocess.check_output(['/usr/bin/docker','inspect',ident],text=True))[0]
def start_ticks(pid):
    s=Path(f'/proc/{pid}/stat').read_text();return int(s[s.rfind(')')+2:].split()[19])


def rotate(iterations,relay_pid,relay_start,retain_chunk_size=None):
    os.umask(0o077)
    if retain_chunk_size is not None and not 1800 <= retain_chunk_size <= 3000:
        raise ValueError('retain_chunk_bound_below_pinned_completion_cap')
    gate=json.loads((PRIVATE/'gate-config.json').read_text())['llm_gate']
    jobs=JobLedger(gate['job_ledger_path'],allowed_root=gate['job_ledger_root']);before=jobs.summary()
    if before['states'].get('ACTIVE',0) or before['inflight_calls'] or before['unknown_calls']:raise ValueError('jobs_not_quiescent')
    cfgpath=PRIVATE/'relay-config.json';cfg=json.loads(cfgpath.read_text());relay=cfg['hindsight_relay']
    old=inspect(relay['container_id']);prepared=json.loads((BASE/'model/prepared.json').read_text())
    if (old['Name']!='/engmem-attempt4-model-api' or old['Id']!=relay['container_id'] or old['Image']!=prepared['image'] or old['Image']!=relay['image_id'] or old['Config']['Labels'].get('engmem.attempt')!='attempt4-model'):raise ValueError('api_identity_mismatch')
    expected=['/usr/bin/python3','-B','-m','engmem.cli','--config',str(cfgpath),'relay']
    argv=Path(f'/proc/{relay_pid}/cmdline').read_bytes().decode().split('\0')[:-1]
    if start_ticks(relay_pid)!=relay_start or argv!=expected:raise ValueError('relay_process_identity_mismatch')
    compose=BASE/'model/compose.json';data=json.loads(compose.read_text())
    if data['services']['api']['image']!=prepared['image'] or data['services']['api']['container_name']!='engmem-attempt4-model-api':raise ValueError('compose_identity_mismatch')
    original=hashlib.sha256(compose.read_bytes()).hexdigest()
    fd=os.pidfd_open(relay_pid)
    try:
        if start_ticks(relay_pid)!=relay_start:raise ValueError('relay_pid_reused')
        signal.pidfd_send_signal(fd,signal.SIGTERM)
    finally:os.close(fd)
    deadline=time.monotonic()+10
    while time.monotonic()<deadline:
        try:
            if start_ticks(relay_pid)!=relay_start:break
        except FileNotFoundError:break
        # Detached child may briefly be a zombie; it no longer holds the socket.
        if Path(f'/proc/{relay_pid}/stat').read_text().split(') ',1)[1].startswith('Z '):break
        time.sleep(.1)
    else:raise TimeoutError('owned_relay_did_not_stop')
    data['services']['api']['environment']['HINDSIGHT_API_REFLECT_MAX_ITERATIONS']=str(iterations)
    if retain_chunk_size is not None:
        for key in ('HINDSIGHT_API_RETAIN_CHUNK_SIZE','HINDSIGHT_API_RETAIN_STRUCTURED_CHUNK_SIZE'):
            data['services']['api']['environment'][key]=str(retain_chunk_size)
    compose.write_text(json.dumps(data,indent=2)+'\n')
    subprocess.run(['/usr/bin/docker','compose','-f',str(compose),'up','-d','--no-deps','--force-recreate','api'],check=True,timeout=60,stdout=subprocess.DEVNULL)
    new=inspect('engmem-attempt4-model-api')
    if new['Image']!=prepared['image'] or new['Config']['Labels'].get('engmem.attempt')!='attempt4-model':raise ValueError('new_api_identity_mismatch')
    relay['container_id']=new['Id'];relay['image_id']=new['Image'];relay['target_ip']=new['NetworkSettings']['Networks'][relay['network']]['IPAddress']
    cfgpath.write_text(json.dumps(cfg,indent=2)+'\n')
    log=(PRIVATE/'relay-rotated.log').open('ab')
    process=subprocess.Popen(expected,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True);log.close()
    receipt={'at':datetime.now(timezone.utc).isoformat(),'iterations':iterations,'retain_chunk_size':retain_chunk_size,'old_container_id':old['Id'],'new_container_id':new['Id'],'image':new['Image'],'old_relay':{'pid':relay_pid,'start_ticks':relay_start},'relay':{'pid':process.pid,'start_ticks':start_ticks(process.pid)},'compose_before_sha256':original,'compose_after_sha256':hashlib.sha256(compose.read_bytes()).hexdigest(),'jobs_before':before,'real_model_calls':0,'production_processes_touched':False}
    out=BASE/'model'/('rotation-'+str(iterations)+'-'+uuid.uuid4().hex[:8]+'.json')
    out.write_text(json.dumps(receipt,indent=2)+'\n')
    deadline=time.monotonic()+100
    while time.monotonic()<deadline:
        if process.poll() is not None:raise RuntimeError('new_relay_exited')
        try:
            with urllib.request.urlopen('http://127.0.0.1:18906/health',timeout=2) as r:
                if r.status==200:receipt['health']='PASS';break
        except OSError:pass
        time.sleep(.3)
    else:raise TimeoutError('new_api_health_unavailable')
    receipt['jobs_after']=jobs.summary()
    if receipt['jobs_after']!=before:raise ValueError('unexpected_job_activity_during_restart')
    out.write_text(json.dumps(receipt,indent=2)+'\n')
    print(json.dumps({'receipt':str(out),'iterations':iterations,'relay':receipt['relay'],'health':receipt['health']}))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--iterations',type=int,choices=(2,3,6),required=True);p.add_argument('--relay-pid',type=int,required=True);p.add_argument('--relay-start',type=int,required=True)
    p.add_argument('--retain-chunk-size',type=int)
    a=p.parse_args();rotate(a.iterations,a.relay_pid,a.relay_start,a.retain_chunk_size)
