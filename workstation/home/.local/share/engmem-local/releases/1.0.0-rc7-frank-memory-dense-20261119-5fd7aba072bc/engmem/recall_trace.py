"""Per-request recall tracing and recent-window health (memory audit 2026-10-18, Phase 1).

One trace per recall: a trace_id; every stage's start and end in microseconds from the request's start; which
stage was active when a deadline or a client disconnect struck; hits and misses of the verified-snapshot cache;
each retrieval provider's outcome (completed, or abandoned at the deadline, and when an abandoned one finished
anyway); result status, reason, tier, source count and frame tokens. Session and scope ids appear only as hashes;
query and memory text never appear.

Traces are appended to <bank state>/traces/recall-YYYY-MM-DD.jsonl (absolute, one file per day, bounded size,
pruned after RETENTION_DAYS) and kept in memory for the recent-window health the status reports.
"""
import contextlib
import hashlib
import json
import os
import threading
import time
import uuid
from collections import deque
from pathlib import Path

RETENTION_DAYS = 30
MAX_FILE_BYTES = 64 * 1024 * 1024
RECENT = 512
_local = threading.local()


def current():
    return getattr(_local, "trace", None)


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else None


class RecallTrace:
    def __init__(self, mode="auto", started=None):
        self.trace_id = uuid.uuid4().hex
        self.t0 = started if started is not None else time.monotonic()
        self.wall = time.time()
        self.mode = mode
        self.stages = []
        self.attrs = {"cache_hits": 0, "cache_misses": 0}
        self.active = "request_received"

    def us(self, at=None):
        return int(((time.monotonic() if at is None else at) - self.t0) * 1e6)

    @contextlib.contextmanager
    def stage(self, name):
        entry, previous = {"name": name, "start_us": self.us()}, self.active
        self.active = name
        try:
            yield entry
            entry.setdefault("outcome", "ok")
        except BaseException as exc:
            entry["outcome"] = type(exc).__name__
            if isinstance(exc, TimeoutError):
                self.attrs.setdefault("deadline_stage", name)  # the innermost stage the deadline struck
            raise
        finally:
            entry["end_us"] = self.us()
            entry["elapsed_us"] = entry["end_us"] - entry["start_us"]
            self.stages.append(entry)
            self.active = previous

    def set(self, **values):
        self.attrs.update(values)

    def bump(self, key, n=1):
        self.attrs[key] = self.attrs.get(key, 0) + n

    def record(self):
        return {"trace_id": self.trace_id, "at": round(self.wall, 3), "mode": self.mode, "total_us": self.us(),
                "stages": self.stages, **self.attrs}


@contextlib.contextmanager
def active(trace):
    """Make `trace` the current trace of this thread (the request thread) for nested instrumentation."""
    previous = current()
    _local.trace = trace
    try:
        yield trace
    finally:
        _local.trace = previous


class TraceSink:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.lock = threading.Lock()
        self.recent = deque(maxlen=RECENT)
        self._day = None

    def _file(self, now):
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if day != self._day:
            self._day = day
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            cutoff = now - RETENTION_DAYS * 86400
            for old in self.directory.glob("recall-*.jsonl"):
                try:
                    if old.stat().st_mtime < cutoff:
                        old.unlink()
                except OSError:
                    pass
        return self.directory / f"recall-{day}.jsonl"

    def write(self, record):
        with self.lock:
            self.recent.append(record)
            try:
                path = self._file(record.get("at", time.time()))
                if path.exists() and path.stat().st_size > MAX_FILE_BYTES:
                    return
                with open(path, "a", encoding="utf-8") as stream:
                    os.chmod(path, 0o600)
                    stream.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
            except OSError:
                pass

    def event(self, record):
        """A late event about an earlier trace (e.g. an abandoned provider that finished after the deadline)."""
        self.write({"at": round(time.time(), 3), **record})


def percentile(values, p):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, int(round((p / 100) * (len(values) - 1))))]


def recent_health(records, *, now=None, window_s=900, budget_ms=1500):
    """Health of recall from the recent window only (lifetime counters are telemetry, not state)."""
    now = time.time() if now is None else now
    window = [r for r in records if "trace_id" in r and now - r.get("at", 0) <= window_s]
    statuses = {}
    for r in window:
        statuses[r.get("status")] = statuses.get(r.get("status"), 0) + 1
    total = len(window)
    unavailable = statuses.get("unavailable", 0)
    rate = (unavailable / total) if total else None
    totals = [r["total_us"] / 1000 for r in window if r.get("total_us") is not None]
    by_stage = {}
    for r in window:
        for s in r.get("stages", []):
            by_stage.setdefault(s["name"], []).append(s.get("elapsed_us", 0) / 1000)
    last10 = [r.get("status") for r in window[-10:]]
    if not total:
        state = "STALE"  # nothing observed in the window: no claim either way
    elif rate <= 0.2 and (percentile(totals, 95) or 0) <= budget_ms:
        state = "HEALTHY"
    elif rate <= 0.6:
        state = "DEGRADED"
    else:
        state = "UNAVAILABLE"
    # The window still carries failures, but the latest ten requests all succeeded: the failures are behind it.
    recent_ms = [r["total_us"] / 1000 for r in window[-10:] if r.get("total_us") is not None]
    if (state in ("DEGRADED", "UNAVAILABLE") and len(last10) == 10 and "unavailable" not in last10
            and (percentile(recent_ms, 95) or 0) <= budget_ms):
        state = "RECOVERING"
    reasons = {}
    for r in window:
        if r.get("status") == "unavailable":
            reasons[r.get("reason") or "unknown"] = reasons.get(r.get("reason") or "unknown", 0) + 1
    deadline_stage = {}
    for r in window:
        if r.get("deadline_stage"):
            deadline_stage[r["deadline_stage"]] = deadline_stage.get(r["deadline_stage"], 0) + 1
    return {"state": state, "sampled_at": round(now, 3), "expires_at": round(now + 60, 3), "window_s": window_s,
            "requests": total, "statuses": statuses, "unavailable_rate": None if rate is None else round(rate, 3),
            "latency_ms": {"p50": percentile(totals, 50), "p95": percentile(totals, 95), "p99": percentile(totals, 99)},
            "stage_ms_p95": {name: percentile(values, 95) for name, values in by_stage.items()},
            "unavailable_reasons": reasons, "deadline_stage": deadline_stage, "last10": last10}
