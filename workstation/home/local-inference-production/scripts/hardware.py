"""Fresh hardware classification. Only an explicit reboot request latches this boot."""
import json,subprocess,sys,re,time,os,uuid,hashlib
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; STATE=ROOT/'gateway/state'
UUIDS={'GPU-8897f327-ceb9-4fab-b84e-d34b24f0b584','GPU-0506b796-f8ea-b40c-616d-5e9d43a9e175'}
def command(args):return subprocess.check_output(args,text=True,stderr=subprocess.STDOUT,timeout=20).strip()
def save(path,value):
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp');tmp.write_text(json.dumps(value,indent=2)+'\n');os.replace(tmp,path)
def boot():return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
def read(path,default=None):
    try:return json.loads(path.read_text())
    except FileNotFoundError:return default

def classify(rows,journal):
    actions={r['recovery'].lower() for r in rows}
    if 'reboot' in actions or re.search(r'Xid[^\n]*:\s*154\b[^\n]*Node Reboot',journal,re.I):return 'REBOOT_REQUIRED'
    if len(rows)!=2 or {r['uuid'] for r in rows}!=UUIDS:return 'GPU_UNAVAILABLE_RETRY'
    if actions & {'reset','drain and reset','drain p2p'}:return 'GPU_RESET_REQUIRED'
    if actions!={'none'}:return 'GPU_UNAVAILABLE_RETRY'
    if re.search(r'NVRM: Xid|fallen off|AER:.*(?:error|fatal)',journal,re.I):return 'RESTART_APP_PROBES_REQUIRED'
    return 'HEALTHY'

def observe():
    current=boot();cursor=STATE/'hardware-cursor.json';saved=read(cursor,{})
    if saved.get('boot_id')!=current:
        raw=command(['journalctl','-k','-b','-n','1','--show-cursor','--no-pager'])
        saved={'boot_id':current,'cursor':re.search(r'-- cursor: (.+)',raw).group(1)};save(cursor,saved)
    journal=command(['journalctl','-k','-b','--after-cursor',saved['cursor'],'--show-cursor','--no-pager'])
    rows=[];error=None
    try:
        raw=command(['nvidia-smi','--query-gpu=uuid,memory.used,memory.free,gpu_recovery_action','--format=csv,noheader,nounits'])
        rows=[dict(zip(['uuid','used','free','recovery'],[x.strip() for x in row.split(',')])) for row in raw.splitlines()]
        state=classify(rows,journal)
    except Exception as exc:state='GPU_UNAVAILABLE_RETRY';error=str(exc)
    latch=read(STATE/'hardware-blocked.json',{})
    if latch.get('boot_id')==current and latch.get('state')=='REBOOT_REQUIRED':state='REBOOT_REQUIRED'
    result={'boot_id':current,'state':state,'gpus':rows,'journal':journal,'error':error,'epoch':time.time()}
    if state=='REBOOT_REQUIRED':save(STATE/'hardware-blocked.json',result)
    save(STATE/'hardware-observation.json',result)
    return result

def check():
    result=observe();pending=read(STATE/'recovery-status.json',{})
    if pending.get('boot_id')==result['boot_id'] and pending.get('state') not in (None,'IDLE','RECOVERED'):raise RuntimeError(pending['state'])
    if result['state']!='HEALTHY':raise RuntimeError(result['state'])
    return {**result,'new_xid8':False,'restart_app_not_before_epoch':0}
if __name__=='__main__':
    try:print(json.dumps(check()))
    except Exception as error:print(json.dumps({'error':str(error)}));sys.exit(1)
