"""Fail-fast pre-start gate for qwen27b.service.

A start issued while the owned-recovery worker still holds an unresolved
attempt (RECOVERING/RETRY_WAIT) or while the hardware classification is not
HEALTHY is doomed: local-gpu-recovery will stop the fresh instance mid-load
(observed 2026-09-26 05:54: start killed 26s in, container seed wasted).
This gate reuses the exact admission semantics the gateway already applies
(scripts/hardware.py check(): recovery-status clean AND hardware HEALTHY)
so manual and out-of-band starts fail immediately with the blocker named,
instead of being killed later. The unit's Restart=on-failure (drop-in
90-ai-stack.conf, RestartSec=10) turns a refused start into a 10s retry
loop; the drop-in that installs this gate bounds it with StartLimit*
settings, after which the unit rests in failed state until the gateway's
recover() path (reset-failed + start, which it runs once its own identical
hardwareGate opens) or an operator revives it.

Operator escape hatch: touch gateway/state/recovery-gate-override to bypass
this gate for exceptional, explicitly intended starts (the recovery worker is
still free to stop a backend whose hardware state demands it).
"""
import json,os,shlex,subprocess,sys
from pathlib import Path

ROOT=Path(os.environ.get('RECOVERY_GATE_ROOT','/home/frank/local-inference-production'))
HW_CMD=os.environ.get('RECOVERY_GATE_HW_CMD') # test hook; default: the real hardware.py
OVERRIDE=ROOT/'gateway/state/recovery-gate-override'

def main():
    if OVERRIDE.exists():
        print(json.dumps({'recovery_gate':'OVERRIDE','detail':str(OVERRIDE)}),file=sys.stderr)
        return 0
    cmd=shlex.split(HW_CMD) if HW_CMD else ['/usr/bin/python3','-B','-I',str(ROOT/'scripts/hardware.py')]
    run=subprocess.run(cmd,text=True,capture_output=True,timeout=60)
    if run.returncode==0:
        try:state=json.loads(run.stdout).get('state','?')
        except ValueError:state='?'
        print(json.dumps({'recovery_gate':'PASS','hardware_state':state}))
        return 0
    detail=run.stdout.strip() or run.stderr.strip()
    try:detail=json.loads(detail).get('error',detail)
    except ValueError:pass
    print(f"RECOVERY_GATE_BLOCKED: {detail} — recovery/hardware 未澄清,启动必被 owned-recovery 停止。"
          f"等待自动恢复(gateway 会自动重拉)；若 start-limit 已触发: systemctl --user reset-failed qwen27b.service；"
          f"确需强制: touch {OVERRIDE} 后重试。",file=sys.stderr)
    print(json.dumps({'recovery_gate':'BLOCKED','hardware_error':str(detail)[:200]}),file=sys.stderr)
    return run.returncode or 1

if __name__=='__main__':
    try:sys.exit(main())
    except subprocess.TimeoutExpired:
        print('RECOVERY_GATE_BLOCKED: hardware.py timeout',file=sys.stderr);sys.exit(1)
