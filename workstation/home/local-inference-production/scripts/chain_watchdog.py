"""Operator visibility for the dense recovery chain.

The owned-recovery worker (recovery.py) and the gateway scheduler are both
correct by design but silent while they wait: recovery retries about every
5 minutes until the hardware classification clears and its idle proof can
run, and the gateway retries about every 5 seconds until the same hardware
gate opens. During the 2026-09-26 Xid-31 incident this produced a ~110
minute serving gap with zero operator-visible signals, while a crashed
desktop game held 487 MiB of GPU0 and silently gated the whole chain.

This watchdog classifies the chain into

  SERVING        unit live and relay answering
  STARTING       unit live, relay not ready yet; escalates to an alert if the
                 startup exceeds STARTUP_GRACE_S (hung startup)
  BLOCKED        unit down and the recovery/hardware gate closed (actionable
                 detail: which state, which retry, which process holds GPU
                 memory; own VLLM leftovers are reported without kill advice
                 because the recovery owned-stop path cleans them itself)
  UNGATED_DOWN   unit down, every gate open: the gateway should have started
                 the model within seconds (bounded by UNGATED_GRACE_S)
  GATEWAY_DOWN   the scheduler itself is gone

and surfaces the non-serving states as journal records plus desktop
notifications (BLOCKED grace 60s, others after their own grace, globally
deduplicated to one notification per NOTIFY_REPEAT_S regardless of state
flapping), with the journal recording every transition.

Side effects, exactly: appends journal lines via stdout, sends notify-send
messages, and writes its own status file gateway/state/chain-watchdog.json.
If BOTH production observers (gateway gate + recovery loop) have gone silent
for >HW_STALE_S it re-runs scripts/hardware.py — the same observation command
those two already run continuously; hardware.py only refreshes the shared
hardware-observation.json snapshot (atomic tmp+rename).

Decision inputs: systemctl state of qwen27b.service and
local-model-switch.service, gateway/state/recovery-status.json,
gateway/state/hardware-observation.json, nvidia-smi compute apps, and relay
/health.
"""
import json,os,subprocess,sys,time,urllib.request
from pathlib import Path

ROOT=Path('/home/frank/local-inference-production')
SERVICE='qwen27b.service'; GATEWAY='local-model-switch.service'
RELAY='http://127.0.0.1:18082/health'
POLL_S=20; STARTUP_GRACE_S=360; UNGATED_GRACE_S=90; BLOCKED_GRACE_S=60
NOTIFY_REPEAT_S=600; HW_STALE_S=90
CLEAN_RECOVERY={'',None,'IDLE','RECOVERED'}
ALERT_GRACE={'BLOCKED':BLOCKED_GRACE_S,'STARTING':STARTUP_GRACE_S,
             'UNGATED_DOWN':UNGATED_GRACE_S,'GATEWAY_DOWN':0}

def read(path,default=None):
    try:return json.loads(Path(path).read_text())
    except (FileNotFoundError,ValueError):return default

def unit(name):
    raw=subprocess.run(['/usr/bin/systemctl','--user','show',name,'-p','ActiveState','-p','SubState','-p','MainPID'],
                       text=True,capture_output=True,timeout=20).stdout
    return dict(x.split('=',1) for x in raw.splitlines())

def relay_ok():
    try:
        with urllib.request.urlopen(RELAY,timeout=3) as r:return r.status==200
    except Exception:return False

def hardware_state(state_dir):
    path=Path(state_dir)/'hardware-observation.json'
    row=read(path) or {}
    fresh=row.get('epoch') and time.time()-float(row['epoch'])<=HW_STALE_S
    if not fresh:
        subprocess.run(['/usr/bin/python3','-B','-I',str(ROOT/'scripts/hardware.py')],
                       capture_output=True,timeout=60)  # same refresh the gateway/recovery loops run; rc irrelevant
        row=read(path) or {}
    return row.get('state','UNKNOWN')

def recovery_snapshot(state_dir):
    row=read(Path(state_dir)/'recovery-status.json') or {}
    return {'state':row.get('state','IDLE'),'reason':row.get('reason',''),
            'attempt':row.get('attempt',0),'next_retry_epoch':row.get('next_retry_epoch')}

def consumers():
    try:
        raw=subprocess.run(['nvidia-smi','--query-compute-apps=pid,used_memory','--format=csv,noheader,nounits'],
                           text=True,capture_output=True,timeout=20).stdout
    except Exception:return []
    out=[]
    for line in raw.splitlines():
        if ',' not in line:continue
        pid,_,mib=line.partition(',')
        pid=pid.strip()
        if not pid.isdigit():continue
        try:name=subprocess.run(['ps','-p',pid,'-o','comm='],text=True,capture_output=True,timeout=5).stdout.strip() or '?'
        except Exception:name='?'
        out.append({'pid':int(pid),'mib':mib.strip(),'name':name})
    return out

def describe_consumers(all_consumers):
    """Own-backend leftovers get no kill advice (recovery cleans them itself);
    only genuinely foreign processes get the 'end this process' hint."""
    owned=[c for c in all_consumers if 'vllm' in c['name'].lower() or 'enginecore' in c['name'].lower()]
    foreign=[c for c in all_consumers if not ('vllm' in c['name'].lower() or 'enginecore' in c['name'].lower())]
    parts=[]
    if foreign:
        parts.append('异构GPU占用: '+'; '.join(f"PID {c['pid']} {c['name']} {c['mib']}MiB" for c in foreign)
                     +' — 结束该进程可立即解除阻塞')
    if owned:
        parts.append('owned后端残留: '+'; '.join(f"PID {c['pid']} {c['name']} {c['mib']}MiB" for c in owned)
                     +' — owned-stop/recovery 流程会自行清理,勿手动 kill')
    if not parts:parts.append('异构GPU占用: 无')
    return parts

def decide(snap):
    """Pure classification: snapshot dict -> (key, urgency, message)."""
    live=snap['unit_state'] in ('active','activating','reloading')
    rec=snap['recovery']; pending=rec['state'] not in CLEAN_RECOVERY
    dirty=snap['hw_state']!='HEALTHY'  # UNKNOWN counts as dirty: the observation itself is unavailable
    if live and snap['relay_ok']:return ('SERVING','normal','')
    if live:
        if snap['unit_sub']=='auto-restart':
            return ('BLOCKED','critical',
                f"dense 启动被门禁拒绝(auto-restart): 硬件={snap['hw_state']} 恢复={rec['state']}"
                f"(reason={rec['reason'] or '-'},attempt={rec['attempt']}) — 等 gateway/recovery 自动放行;"
                f"强制: touch {ROOT/'gateway/state/recovery-gate-override'}")
        return ('STARTING','normal',f"dense 启动中,relay 未就绪 (unit={snap['unit_state']}/{snap['unit_sub']})")
    if pending or dirty:
        parts=[f"硬件={snap['hw_state']}"+(' (观测不可用,两个生产观察者可能都已停止)' if snap['hw_state']=='UNKNOWN' else ''),
               f"恢复={rec['state']}(reason={rec['reason'] or '-'}"]
        if rec['state']=='RETRY_WAIT' and rec['next_retry_epoch']:
            parts[1]+=f",下次重试~{max(0,int(float(rec['next_retry_epoch'])-time.time()))}s"
        parts[1]+=f",attempt={rec['attempt']})"
        parts+=describe_consumers(snap['foreign'])
        parts.append('自动恢复会完成并自动重拉,无需人工;强制: touch %s'%((ROOT/'gateway/state/recovery-gate-override'),))
        return ('BLOCKED','critical','dense 停机等待恢复: '+' '.join(parts))
    if not snap['gateway_active']:
        return ('GATEWAY_DOWN','critical',
                f"dense 未运行且调度器 {GATEWAY} 不在运行 — systemctl --user start {GATEWAY}")
    return ('UNGATED_DOWN','critical',
            f"dense 未运行但门禁已放行(硬件={snap['hw_state']},恢复={rec['state']}) — gateway 应在数秒内自动重拉;"
            f"持续未拉起查 journalctl --user -u {GATEWAY}")

def notify(body,urgency):
    subprocess.run(['notify-send','-u',urgency,'-a','dense-chain-watchdog','-t',str(30_000),
                    'dense 生产链',body[:400]],capture_output=True,timeout=15)

def collect(state_dir):
    q=unit(SERVICE);g=unit(GATEWAY)
    return {'unit_state':q.get('ActiveState','unknown'),'unit_sub':q.get('SubState',''),
            'main_pid':q.get('MainPID','0'),'relay_ok':relay_ok(),
            'hw_state':hardware_state(state_dir),'recovery':recovery_snapshot(state_dir),
            'foreign':consumers(),'gateway_active':g.get('ActiveState')=='active'}

def run_once(root):
    snap=collect(Path(root)/'gateway/state');key,urgency,message=decide(snap)
    return key,urgency,message,snap,Path(root)/'gateway/state'

def main():
    root=ROOT
    if '--root' in sys.argv:root=Path(sys.argv[sys.argv.index('--root')+1])
    once='--once' in sys.argv
    state_key=None;since=0.0;last_notify=None
    while True:
        try:
            key,urgency,message,snap,state_dir=run_once(root)
            now=time.monotonic()
            if key!=state_key:
                print(json.dumps({'event':'chain_state','state':key,'unit':f"{snap['unit_state']}/{snap['unit_sub']}",
                    'hw':snap['hw_state'],'recovery':snap['recovery']['state'],'gateway':snap['gateway_active'],
                    'foreign':len(snap['foreign']),'epoch':time.time()}),flush=True)
                if key=='SERVING' and state_key in ALERT_GRACE:
                    last_notify=None  # a completed recovery re-arms alerts: a fresh episode must notify at once
                state_key=key;since=now
            # Global notify dedupe: one notification per NOTIFY_REPEAT_S across
            # transitions, so state flapping cannot cause notification fatigue.
            due=last_notify is None or (now-last_notify)>=NOTIFY_REPEAT_S
            if key in ALERT_GRACE and (now-since)>=ALERT_GRACE[key] and due:
                print(json.dumps({'event':'chain_alert','state':key,'message':message,'epoch':time.time()}),flush=True)
                if not once:
                    try:notify(message,urgency)
                    except Exception as exc:print(json.dumps({'event':'notify_failed','error':str(exc)}),flush=True)
                last_notify=now
            try:(state_dir/'chain-watchdog.json').write_text(json.dumps({'state':key,'epoch':time.time()},indent=1)+'\n')
            except OSError:pass
            if once:
                print(json.dumps({'decision':key,'message':message,'snapshot':snap},ensure_ascii=False))
                return
        except Exception as exc:
            print(json.dumps({'event':'watchdog_retry','error':str(exc),'epoch':time.time()}),flush=True)
        if once:break
        time.sleep(POLL_S)

if __name__=='__main__':main()
