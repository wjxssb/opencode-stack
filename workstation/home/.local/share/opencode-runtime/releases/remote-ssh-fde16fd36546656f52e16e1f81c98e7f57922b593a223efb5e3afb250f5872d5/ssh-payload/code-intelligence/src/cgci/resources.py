"""Resource admission and a coalescing background queue for the appliance.

Limits apply before work starts, rather than relying on swap or the OOM killer.
Unknown host memory fails closed for background work; read queries stay usable.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional


def memory_snapshot() -> dict:
    result = {"available_bytes": None, "cgroup_bytes": None, "cgroup_high_bytes": None}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                result["available_bytes"] = int(line.split()[1]) * 1024
                break
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                group = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
                # A parent service/slice may own the actual memory limit.
                while group != Path("/sys/fs"):
                    current = group / "memory.current"
                    if current.exists():
                        limits = []
                        for name in ("memory.high", "memory.max"):
                            limit_path = group / name
                            if limit_path.exists():
                                raw = limit_path.read_text().strip()
                                if raw != "max":
                                    limits.append(int(raw))
                        if limits:
                            usage, limit = int(current.read_text()), min(limits)
                            old_limit = result["cgroup_high_bytes"]
                            if not old_limit or usage / max(limit, 1) > result["cgroup_bytes"] / max(old_limit, 1):
                                result["cgroup_bytes"] = usage
                                result["cgroup_high_bytes"] = limit
                    if group == Path("/sys/fs/cgroup"):
                        break
                    group = group.parent
                break
    except (OSError, ValueError):
        pass
    return result


def background_block_reason() -> Optional[str]:
    snap = memory_snapshot()
    available = snap["available_bytes"]
    reserve = int(os.environ.get("CGCI_MIN_AVAILABLE_MIB", "2048")) * 1024 * 1024
    if available is None:
        return "MEMORY_STATUS_UNAVAILABLE"
    if available < reserve:
        return "HOST_MEMORY_PRESSURE"
    if snap["cgroup_high_bytes"] and snap["cgroup_bytes"] >= snap["cgroup_high_bytes"] * 0.85:
        return "SERVICE_MEMORY_PRESSURE"
    return None


class DebouncedWorker:
    """One thread, one pending entry per key, and one executing action.

    Rescheduling a running key produces one follow-up; cancellation never
    pretends to stop an action already running. Idle queues allocate no thread.
    """
    def __init__(self, action: Callable[[str], None], *, max_pending: int = 64,
                 admitted: Callable[[], bool] = lambda: True,
                 on_error: Callable[[Exception], None] = lambda exc: None):
        self.action, self.admitted, self.on_error = action, admitted, on_error
        self.max_pending = max_pending
        self.pending: dict[str, float] = {}
        self.condition = threading.Condition()
        self.closed = False
        self.thread: Optional[threading.Thread] = None

    def schedule(self, key: str, delay: float = 0) -> None:
        with self.condition:
            if self.closed:
                raise RuntimeError("BACKGROUND_WORKER_CLOSED")
            if key not in self.pending and len(self.pending) >= self.max_pending:
                raise RuntimeError("BACKGROUND_QUEUE_FULL")
            self.pending[key] = time.monotonic() + max(0, delay)
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="cgci-lexical", daemon=True)
                self.thread.start()
            self.condition.notify_all()

    def _run(self) -> None:
        while True:
            with self.condition:
                if self.closed:
                    return
                if not self.pending:
                    self.condition.wait()
                    continue
                key = min(self.pending, key=self.pending.get)
                wait = self.pending[key] - time.monotonic()
                if wait > 0 or not self.admitted():
                    self.condition.wait(timeout=min(max(wait, 0.25), 2))
                    continue
                del self.pending[key]
            try:
                self.action(key)
            except Exception as exc:
                self.on_error(exc)

    def close(self, timeout: float = 2) -> None:
        with self.condition:
            self.closed = True
            self.pending.clear()
            self.condition.notify_all()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=timeout)
