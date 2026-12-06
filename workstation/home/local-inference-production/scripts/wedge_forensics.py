"""Bounded, best-effort forensics for a live GPU wedge.

Called by the recovery controller after an owned stall is positively
established, in parallel with the owned stop dispatch. The GPU is already
wedged at that point; this module only reads state (nvidia-smi, /proc,
cuda-gdb) and never modifies the container. Every step has a hard deadline,
a failure is recorded and skipped, and nothing here can change or block the
recovery decision.

cuda-gdb runs as root, so it is pinned to a root-owned, digest-verified
binary under /opt; PATH lookups and user-writable binaries are refused.

Artifacts land in <recovery-run>/wedge/ for later audit.
"""
import hashlib
import json
import os
import stat
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DISABLE_MARKER = ROOT / 'recovery/DISABLE_WEDGE_FORENSICS'
TOOL_DIR = Path('/opt/dense-wedge-forensics')
CUDA_GDB = TOOL_DIR / 'bin/cuda-gdb-minimal'
SHA256SUMS = TOOL_DIR / 'SHA256SUMS'
FORENSIC_REASONS = frozenset({
    'OWNED_NVIDIA_TP_FAILED',
    'OWNED_NVIDIA_RPC_STALLED_90S',
    'OWNED_NVIDIA_QUARANTINE',
    'BACKEND_UNRESPONSIVE_120S',
    'INCOMPLETE_RECOVERY',
    'OWNED_NVIDIA_ORPHAN',
})
FALLBACK_BUDGET_S = 100.0


def _budget_seconds(budget_s):
    """Lazy parse: a bad environment value must never break the controller."""
    value = os.environ.get('WEDGE_FORENSICS_BUDGET_S', str(FALLBACK_BUDGET_S)) if budget_s is None else budget_s
    try:
        value = float(value)
    except (TypeError, ValueError):
        return FALLBACK_BUDGET_S
    return value if value > 0 else 0.0


def _root_owned_readonly(info, label):
    if info.st_uid != 0 or (info.st_mode & 0o022):
        return f'{label} is not root-owned/read-only'
    return None


def _trusted_gdb():
    for label, path in (('tool dir', TOOL_DIR), ('bin dir', TOOL_DIR / 'bin')):
        try:
            info = path.lstat()
        except OSError as exc:
            return None, f'{label} unavailable: {exc}'
        if not stat.S_ISDIR(info.st_mode):
            return None, f'{label} is not a directory'
        problem = _root_owned_readonly(info, label)
        if problem:
            return None, problem
    try:
        info = CUDA_GDB.lstat()
    except OSError as exc:
        return None, f'cuda-gdb unavailable: {exc}'
    if not stat.S_ISREG(info.st_mode):
        return None, 'cuda-gdb is not a regular file'
    problem = _root_owned_readonly(info, 'cuda-gdb')
    if problem:
        return None, problem
    try:
        sums_info = SHA256SUMS.lstat()
        lines = SHA256SUMS.read_text().splitlines()
    except OSError as exc:
        return None, f'SHA256SUMS unavailable: {exc}'
    problem = _root_owned_readonly(sums_info, 'SHA256SUMS')
    if problem:
        return None, problem
    relative = CUDA_GDB.relative_to(TOOL_DIR)
    digest = None
    for line in lines:
        parts = line.split()
        if len(parts) == 2 and Path(parts[1]) == relative:
            digest = parts[0].lower()
            break
    if not digest:
        return None, 'cuda-gdb digest not pinned'
    actual = hashlib.sha256(CUDA_GDB.read_bytes()).hexdigest()
    if actual != digest:
        return None, 'cuda-gdb digest mismatch'
    return CUDA_GDB, None


def _run(args, timeout, sudo=False):
    argv = (['sudo', '-n'] if sudo else []) + list(args)
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return dict(argv=argv, returncode=done.returncode, timeout=False,
                    stdout=done.stdout or '', stderr=done.stderr or '',
                    stdout_bytes=len(done.stdout or ''))
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or b''
        return dict(argv=argv, returncode=None, timeout=True,
                    stdout=out.decode(errors='replace') if isinstance(out, bytes) else str(out),
                    stderr='TIMEOUT', stdout_bytes=0)
    except OSError as exc:
        return dict(argv=argv, returncode=None, timeout=False, stdout='',
                    stderr=f'OSError: {exc}', stdout_bytes=0)


def _save(path, value):
    text = value if isinstance(value, str) else json.dumps(value, indent=2, sort_keys=True)
    path.write_text(text if text.endswith('\n') else text + '\n')
    return path


def _step_timeout(deadline, cap, minimum=1.0):
    """Bound every subprocess by both its own cap and the global deadline."""
    left = deadline - time.monotonic()
    if left < minimum:
        return None
    return max(minimum, min(cap, left))


def compute_apps(timeout=15):
    """Host PIDs currently owning a GPU, with the owning GPU UUID."""
    step = _run(['nvidia-smi', '--query-compute-apps=pid,gpu_uuid,process_name,used_memory',
                 '--format=csv,noheader,nounits'], timeout=timeout)
    rows = []
    for line in step['stdout'].splitlines():
        parts = [x.strip() for x in line.split(',')]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        rows.append(dict(pid=pid, gpu_uuid=parts[1],
                         process_name=parts[2] if len(parts) > 2 else '',
                         used_memory_mib=parts[3] if len(parts) > 3 else ''))
    return step, rows


def _pid_artifacts(directory, pid, deadline, errors):
    body = []
    for label, args, sudo in (
            ('ps', ['ps', '-o', 'pid,ppid,stat,etime,wchan:40,cmd', '-p', str(pid)], False),
            ('status', ['cat', f'/proc/{pid}/status'], False),
            ('stack', ['sh', '-c', f'for t in /proc/{pid}/task/*; do echo "== $t"; cat "$t/stack" 2>&1; done'], True)):
        timeout = _step_timeout(deadline, 10)
        if timeout is None:
            body.append(f'##### {label} skipped: budget exhausted')
            errors.append(f'budget exhausted before {label} pid={pid}')
            continue
        step = _run(args, timeout=timeout, sudo=sudo)
        body.append(f'##### {label} returncode={step["returncode"]} timeout={step["timeout"]}')
        body.append(step['stdout'] if step['stdout'].strip() else (step['stderr'] or '(empty)'))
    return _save(directory / f'proc-{pid}.txt', '\n'.join(body))


def _cuda_gdb_artifacts(directory, gdb, pid, deadline):
    timeout = _step_timeout(deadline, 40, minimum=10)
    if timeout is None:
        return None
    commands = ['set pagination off', 'set confirm off',
                'info cuda kernels', 'info threads', 'thread apply all bt 12', 'detach']
    argv = [str(gdb), '-p', str(pid), '-batch']
    for command in commands:
        argv += ['-ex', command]
    step = _run(['timeout', '-k', '5', str(int(timeout))] + argv, timeout=timeout + 8, sudo=True)
    # A killed debugger can leave the tracee in a ptrace group-stop; SIGCONT
    # only affects that process, which the owned stop is about to kill anyway.
    resume = _run(['kill', '-CONT', str(pid)], timeout=5, sudo=True)
    body = [f'##### cuda-gdb attach pid={pid} returncode={step["returncode"]} timeout={step["timeout"]}']
    body.append('# command: ' + ' '.join(step['argv']))
    body.append(step['stdout'] if step['stdout'].strip() else '(no stdout)')
    if step['stderr'].strip():
        body.append('##### stderr')
        body.append(step['stderr'])
    body.append(f'##### sigcont-fallback returncode={resume["returncode"]}')
    return _save(directory / f'cuda-gdb-{pid}.txt', '\n'.join(body))


def _capture_steps(result, directory, budget):
    deadline = time.monotonic() + budget
    gdb, gdb_error = _trusted_gdb()
    result['cuda_gdb'] = str(gdb) if gdb else None
    if gdb_error:
        result['errors'].append(f'cuda-gdb refused: {gdb_error}')

    # 1. Full GPU inventory (utilization, recovery action, clocks, temps).
    timeout = _step_timeout(deadline, 25)
    if timeout is None:
        result['errors'].append('budget exhausted before nvidia-smi -q')
    else:
        step = _run(['nvidia-smi', '-q'], timeout=timeout)
        result['artifacts'].append(str(_save(directory / 'nvidia-smi-q.txt', step['stdout'] or step['stderr'])))

    # 2. Owning host PIDs.
    timeout = _step_timeout(deadline, 15)
    if timeout is None:
        result['errors'].append('budget exhausted before compute-apps')
        step, apps = dict(stdout='', stderr='TIMEOUT'), []
    else:
        step, apps = compute_apps(timeout=timeout)
    result['artifacts'].append(str(_save(directory / 'compute-apps.txt',
                                         json.dumps(apps, indent=2) + '\n' + step['stdout'])))
    result['gpu_pids'] = [row['pid'] for row in apps]
    for row in apps:
        result['artifacts'].append(str(_pid_artifacts(directory, row['pid'], deadline, result['errors'])))

    # 3. cuda-gdb: decisive evidence for the wedged kernel. Deadline aware.
    for pid in result['gpu_pids']:
        if not gdb:
            break
        artifact = _cuda_gdb_artifacts(directory, gdb, pid, deadline)
        if artifact is None:
            result['errors'].append(f'budget exhausted before cuda-gdb pid={pid}')
            break
        result['artifacts'].append(str(artifact))

    # 4. Kernel ring tail around the wedge.
    timeout = _step_timeout(deadline, 15)
    if timeout is None:
        result['errors'].append('budget exhausted before kernel tail')
    else:
        step = _run(['journalctl', '-k', '-b', '--no-pager', '-n', '200'], timeout=timeout)
        result['artifacts'].append(str(_save(directory / 'kernel-tail.txt', step['stdout'])))
        timeout = _step_timeout(deadline, 15)
        if timeout is not None:
            step = _run(['dmesg', '-T'], timeout=timeout)
            tail = '\n'.join(step['stdout'].splitlines()[-150:])
            result['artifacts'].append(str(_save(directory / 'dmesg-tail.txt', tail)))


def capture(run_dir, reason, budget_s=None):
    """Capture wedge evidence into <run_dir>/wedge. Never raises."""
    run = Path(run_dir)
    result = dict(reason=reason, started_epoch=time.time(), state='SKIPPED',
                  artifacts=[], errors=[])
    if reason not in FORENSIC_REASONS:
        result['errors'].append('reason not eligible')
        return result
    if DISABLE_MARKER.exists():
        result['errors'].append(f'disabled by {DISABLE_MARKER}')
        return result
    directory = run / 'wedge'
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result['errors'].append(f'mkdir failed: {exc}')
        return result
    result['state'] = 'CAPTURING'
    result['budget_seconds'] = _budget_seconds(budget_s)
    try:
        _capture_steps(result, directory, result['budget_seconds'])
    except Exception as exc:  # Capture must never alter the recovery decision.
        result['errors'].append(f'capture failed: {type(exc).__name__}: {exc}')
        result['state'] = 'ERROR'
        return result
    result['finished_epoch'] = time.time()
    result['state'] = 'CAPTURED'
    try:
        seal = {}
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.name != 'manifest.json':
                seal[path.name] = dict(bytes=path.stat().st_size,
                                       sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        result['seal'] = seal
        _save(directory / 'manifest.json', result)
    except Exception as exc:
        result['errors'].append(f'seal failed: {type(exc).__name__}: {exc}')
    return result


def main(argv):
    if len(argv) != 3:
        print('usage: wedge_forensics.py <recovery-run-dir> <reason>')
        return 2
    print(json.dumps(capture(argv[1], argv[2]), indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    import sys
    raise SystemExit(main(sys.argv))
