"""Make only this appliance's workers preferred OOM victims, not Native UI.

This raises the caller's score; it never tries to acquire privilege or lower a
previously stronger score. Native's aggregate slice retains its reviewed cap.
"""
from pathlib import Path

def prefer_worker_victim():
    path = Path('/proc/self/oom_score_adj')
    before = int(path.read_text().strip())
    if before < 500:
        path.write_text('500\n')
    after = int(path.read_text().strip())
    if after < 500 or after < before:
        raise RuntimeError('CIP_WORKER_OOM_PREFERENCE_NOT_APPLIED')
    return {'before':before,'after':after}

if __name__ == '__main__':
    import json
    print(json.dumps(prefer_worker_victim()))
