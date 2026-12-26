"""Owned processes as transient systemd --user units.

Every editor, render and worker a capability starts runs in its own unit named `opencode-capx-<kind>-<id>`. The unit's
cgroup owns the whole process tree, so stop/timeout/crash never leaves an orphan ffmpeg or plug-in behind, and nothing
is ever found or killed by command-line pattern. GPUs are hidden from every unit (all GPUs belong to the resident model).
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from . import boundary

PREFIX = "opencode-capx-"
NAME_RE = re.compile(r"^opencode-capx-[a-z0-9][a-z0-9-]{0,80}$")
NO_GPU_ENV = {
    "CUDA_VISIBLE_DEVICES": "",
    "NVIDIA_VISIBLE_DEVICES": "void",
    "__NV_PRIME_RENDER_OFFLOAD": "0",
    "__GLX_VENDOR_LIBRARY_NAME": "mesa",
    "LIBGL_ALWAYS_SOFTWARE": "1",
    "GALLIUM_DRIVER": "llvmpipe",
}
# by their absolute paths, in the clean environment, through the one host-helper authority (boundary.HOST, host_run): what they start runs outside
# the sandbox, and a search path may lead into a folder agents write (review 41b, finding 2; review 43b, finding 5). What a unit runs is started by
# its absolute path too (start).
SYSTEMCTL = boundary.HOST["systemctl"]
SYSTEMD_RUN = boundary.HOST["systemd-run"]


class UnitError(RuntimeError):
    pass


# Tests inside a PID namespace cannot reach the user's systemd: with OPENCODE_CAP_UNITS=inline a unit is a child process
# in its own process group, owned by this process (and by the namespace). Never set in production.
INLINE = os.environ.get("OPENCODE_CAP_UNITS") == "inline"
_inline: dict = {}


def _inline_state(name: str) -> dict:
    p = _inline.get(name)
    active = p is not None and p.poll() is None
    return {"unit": name, "load": "loaded" if p is not None else "not-found", "active": "active" if active else "inactive",
            "sub": "running" if active else "dead", "pid": p.pid if active else None, "result": "success",
            "exit_status": None if p is None or active else p.returncode, "exit_code": None, "memory_bytes": None,
            "cpu_ns": None, "cgroup": None}


def unit_name(kind: str, ident: str) -> str:
    name = f"{PREFIX}{kind}-{ident}".lower()
    name = re.sub(r"[^a-z0-9-]", "-", name)[:90]
    if not NAME_RE.match(name):
        raise UnitError(f"invalid unit name {name}")
    return name


def _run(argv, **kw) -> subprocess.CompletedProcess:
    return boundary.host_run(argv, **kw)


def start(name: str, argv: list[str], *, env: dict | None = None, cwd: str | None = None, log: str | Path | None = None,
          memory_max: str = "8G", cpu_quota: str = "800%", runtime_max: int = 6 * 3600, nice: int = 10,
          kill_timeout: int = 10, gpu: bool = False) -> dict:
    if not NAME_RE.match(name):
        raise UnitError(f"refusing unit name outside {PREFIX}*: {name}")
    if not argv or not os.path.isabs(argv[0]):
        raise UnitError(f"a unit starts its program by its absolute path, never found on a search path, not {list(argv[:1])}")
    st = state(name)
    if st["active"] in ("active", "activating", "deactivating"):
        raise UnitError(f"unit {name} is already {st['active']}")
    if st["load"] == "loaded":  # a failed unit left behind by --collect race: reset it
        _run([SYSTEMCTL, "--user", "reset-failed", f"{name}.service"], capture_output=True)
    cmd = [SYSTEMD_RUN, "--user", "--quiet", "--collect", f"--unit={name}", "--service-type=exec",
           "-p", f"MemoryMax={memory_max}", "-p", "MemorySwapMax=0", "-p", f"CPUQuota={cpu_quota}",
           "-p", f"RuntimeMaxSec={int(runtime_max)}", "-p", f"Nice={int(nice)}", "-p", "IOWeight=50",
           "-p", "KillMode=control-group", "-p", f"TimeoutStopSec={int(kill_timeout)}", "-p", "SendSIGKILL=yes"]
    if log:
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        cmd += ["-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}"]
    if cwd:
        cmd.append(f"--working-directory={cwd}")
    merged = dict(env or {})
    if not gpu:
        merged.update(NO_GPU_ENV)
    for k, v in merged.items():
        cmd.append(f"--setenv={k}={v}")
    if INLINE:
        out = open(log, "ab") if log else subprocess.DEVNULL
        _inline[name] = subprocess.Popen(argv, cwd=cwd, env={**os.environ, **merged}, stdout=out, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, start_new_session=True)
        return state(name)
    cmd += ["--", *argv]
    p = _run(cmd, capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise UnitError(f"systemd-run failed ({p.returncode}): {p.stderr.strip()[:400]}")
    return state(name)


def state(name: str) -> dict:
    if INLINE:
        return _inline_state(name)
    p = _run([SYSTEMCTL, "--user", "show", f"{name}.service", "--no-pager",
              "-p", "LoadState,ActiveState,SubState,MainPID,Result,ExecMainStatus,ExecMainCode,ControlGroup,"
                    "MemoryCurrent,CPUUsageNSec,ActiveEnterTimestampMonotonic"],
             capture_output=True, text=True, timeout=15)
    kv = dict(line.split("=", 1) for line in p.stdout.splitlines() if "=" in line)

    def num(k):
        try:
            v = int(kv.get(k, ""))
            return None if v >= (1 << 63) - 1 or v == 18446744073709551615 else v
        except ValueError:
            return None
    return {"unit": name, "load": kv.get("LoadState"), "active": kv.get("ActiveState"), "sub": kv.get("SubState"),
            "pid": num("MainPID") or None, "result": kv.get("Result"), "exit_status": num("ExecMainStatus"),
            "exit_code": kv.get("ExecMainCode"), "memory_bytes": num("MemoryCurrent"), "cpu_ns": num("CPUUsageNSec"),
            "cgroup": kv.get("ControlGroup") or None}


def pids(name: str) -> list[int]:
    if INLINE:
        st = _inline_state(name)
        return [st["pid"]] if st["pid"] else []
    cg = state(name).get("cgroup")
    if not cg:
        return []
    f = Path(f"/sys/fs/cgroup{cg}/cgroup.procs")
    try:
        return [int(x) for x in f.read_text().split()]
    except (FileNotFoundError, PermissionError, ValueError):
        return []


def stop(name: str, wait: float = 20.0) -> dict:
    if not NAME_RE.match(name):
        raise UnitError(f"refusing to stop unit outside {PREFIX}*: {name}")
    if INLINE:
        p = _inline.get(name)
        if p is not None and p.poll() is None:
            os.killpg(p.pid, 15)
            try:
                p.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, 9)
                p.wait(timeout=5)
        return state(name)
    _run([SYSTEMCTL, "--user", "stop", f"{name}.service"], capture_output=True, timeout=wait + 15)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        st = state(name)
        if st["active"] in (None, "inactive", "failed") and not pids(name):
            return st
        time.sleep(0.2)
    _run([SYSTEMCTL, "--user", "kill", "--signal=SIGKILL", f"{name}.service"], capture_output=True)
    return state(name)


def kill_main(name: str, signal: str = "SIGKILL") -> None:
    """Fault injection / crash simulation: signal only the unit's main process."""
    if not NAME_RE.match(name):
        raise UnitError("refusing")
    if INLINE:
        p = _inline.get(name)
        if p is not None and p.poll() is None:
            p.send_signal(getattr(__import__("signal"), signal))
        return
    _run([SYSTEMCTL, "--user", "kill", f"--signal={signal}", "--kill-whom=main", f"{name}.service"], capture_output=True)


def list_owned(kind: str | None = None) -> list[dict]:
    if INLINE:
        return [{"unit": n, "load": "loaded", "active": _inline_state(n)["active"], "sub": _inline_state(n)["sub"]}
                for n in _inline if n.startswith(f"{PREFIX}{kind + '-' if kind else ''}")]
    pat = f"{PREFIX}{kind + '-' if kind else ''}*"
    p = _run([SYSTEMCTL, "--user", "list-units", "--all", "--plain", "--no-legend", "--no-pager", f"{pat}.service"],
             capture_output=True, text=True, timeout=15)
    out = []
    for line in p.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].endswith(".service"):
            out.append({"unit": parts[0][:-8], "load": parts[1], "active": parts[2], "sub": parts[3]})
    return out
