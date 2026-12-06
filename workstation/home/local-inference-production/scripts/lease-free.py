import fcntl,json
from pathlib import Path
with Path('/home/frank/nvidia-dense-runtime/state/gpu.lock').open('r+') as f:
    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    print(json.dumps({'lease_free':True}))
