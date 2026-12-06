"""Thermal pacing for batch GPU work (index builds, parsing, evaluations), synchronous.

The same thresholds as the speech daemon's guard (asrnode/guard.py, commit 1e20642): stop at 86 °C core or 84 °C memory,
go on at 80 °C core and 78 °C memory, sample every 2 s at or above 75 °C and every 10 s below. A sampler thread writes
every reading to a CSV (time, core, memory, power, used MiB, state). Batch code calls ``pace()`` before each batch: it
returns at once when the card is cool and blocks while it is hot. Two failed readings in a row raise ``CardLost``.

Power as well as heat (added after 2026-11-13 02:59 UTC: the card left the bus at 68 °C core while drawing 273-294 W, a
minute after a run that had held 82-83 °C at ~296 W for minutes; the 86 °C stop never fired). ``power_budget_w`` keeps the
mean power over the last ``power_window_s`` below the budget by resting between batches, and ``max_busy_s`` of continuous
work is followed by a rest until the card is back at ``rest_to_c``.
"""
from __future__ import annotations

import collections
import csv
import subprocess
import threading
import time
from pathlib import Path

QUERY = "uuid,temperature.gpu,temperature.memory,power.draw,memory.used,utilization.gpu,power.limit"


class CardLost(RuntimeError):
    pass


def read(gpu_uuid=None, command=None):
    cmd = command or ["nvidia-smi", f"--query-gpu={QUERY}", "--format=csv,noheader,nounits"]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if done.returncode != 0:
        return None
    for line in done.stdout.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 7 or (gpu_uuid and p[0] != gpu_uuid):
            continue

        def num(t):
            try:
                return float(t)
            except ValueError:
                return None
        return {"core_c": num(p[1]), "memory_c": num(p[2]), "power_w": num(p[3]), "used_mib": num(p[4]), "util": num(p[5]), "limit_w": num(p[6])}
    return None


class Pacer:
    def __init__(self, csv_path=None, gpu_uuid=None, limit_c=86.0, resume_c=80.0, memory_limit_c=84.0, memory_resume_c=78.0,
                 interval_s=10.0, fast_interval_s=2.0, fast_above_c=75.0, command=None, clock=time.monotonic, sleep=time.sleep,
                 power_budget_w=None, power_window_s=30.0, max_busy_s=None, rest_to_c=60.0, yield_check=None, max_yield_s=120.0):
        self.csv_path, self.gpu_uuid = csv_path, gpu_uuid
        self.limit_c, self.resume_c, self.memory_limit_c, self.memory_resume_c = limit_c, resume_c, memory_limit_c, memory_resume_c
        self.interval_s, self.fast_interval_s, self.fast_above_c = interval_s, fast_interval_s, fast_above_c
        self.command, self.clock, self.sleep = command, clock, sleep
        self.power_budget_w, self.power_window_s, self.max_busy_s, self.rest_to_c = power_budget_w, power_window_s, max_busy_s, rest_to_c
        self.powers = collections.deque()
        # Speech first: while yield_check() says a dictation is running, batch work waits (at most max_yield_s at a time).
        self.yield_check, self.max_yield_s, self.yield_s, self.yields = yield_check, max_yield_s, 0.0, 0
        self.busy_since, self.last_pace = None, None
        self.power_rest_s, self.busy_rests = 0.0, 0
        self.state, self.last, self.misses = "OK", None, 0
        self.max_core_c = self.max_memory_c = self.max_power_w = None
        self.hot_seconds, self.hot_events = 0.0, 0
        self._stop = threading.Event()
        self._cv = threading.Condition()
        self._thread = None
        self._writer = None

    # -- one reading ---------------------------------------------------------------------------------------------------
    def sample(self):
        r = read(self.gpu_uuid, self.command)
        with self._cv:
            if r is None:
                self.misses += 1
                if self.misses >= 2:
                    self.state = "LOST"
            else:
                self.misses = 0
                self.last = r
                core, mem = r["core_c"], r["memory_c"]
                peak = lambda a, b: b if a is None else (a if b is None else max(a, b))
                self.max_core_c, self.max_memory_c = peak(self.max_core_c, core), peak(self.max_memory_c, mem)
                self.max_power_w = peak(self.max_power_w, r["power_w"])
                if r["power_w"] is not None:
                    now = self.clock()
                    self.powers.append((now, r["power_w"]))
                    while self.powers and now - self.powers[0][0] > self.power_window_s:
                        self.powers.popleft()
                hot = (core is not None and core >= self.limit_c) or (mem is not None and self.memory_limit_c is not None and mem >= self.memory_limit_c)
                cool = (core is None or core <= self.resume_c) and (mem is None or self.memory_resume_c is None or mem <= self.memory_resume_c)
                if self.state in ("OK", "LOST") and hot:
                    self.state, self.hot_events = "HOT", self.hot_events + 1
                elif self.state == "HOT" and cool:
                    self.state = "OK"
                elif self.state == "LOST":
                    self.state = "OK"
            self._cv.notify_all()
        if self._writer is not None:
            last = self.last or {}
            self._writer.writerow([round(time.time(), 1), last.get("core_c"), last.get("memory_c"), last.get("power_w"), last.get("used_mib"),
                                   last.get("util"), self.state, last.get("limit_w")])
            self._file.flush()
        return r

    def interval(self):
        core = (self.last or {}).get("core_c") or 0
        mem = (self.last or {}).get("memory_c") or 0
        power = (self.last or {}).get("power_w") or 0
        busy = self.last_pace is not None and self.clock() - self.last_pace < 10
        return self.fast_interval_s if self.state != "OK" or max(core, mem) >= self.fast_above_c or busy or power > 100 else self.interval_s

    def mean_power(self):
        with self._cv:
            values = [w for _, w in self.powers]
        return sum(values) / len(values) if values else None

    # -- thread --------------------------------------------------------------------------------------------------------
    def start(self):
        if self.csv_path:
            Path(self.csv_path).parent.mkdir(parents=True, exist_ok=True)
            self._file = open(self.csv_path, "a", newline="")
            self._writer = csv.writer(self._file)
            if self._file.tell() == 0:
                self._writer.writerow(["unix", "core_c", "memory_c", "power_w", "used_mib", "util", "state", "power_limit_w"])
        self.sample()

        def loop():
            while not self._stop.wait(self.interval()):
                self.sample()
        self._thread = threading.Thread(target=loop, name="thermal-pacer", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=15)
        if self._writer is not None:
            self._file.close()
            self._writer = None

    def pace(self):
        """Blocks while the card is HOT; raises CardLost when it does not answer."""
        began = self.clock()
        with self._cv:
            while self.state == "HOT":
                self._cv.wait(timeout=self.fast_interval_s * 2)
            if self.state == "LOST":
                raise CardLost("GPU_LOST")
        waited = self.clock() - began
        self.hot_seconds += waited
        now = self.clock()
        if self.busy_since is None or self.last_pace is None or now - self.last_pace > 10:
            self.busy_since = now
        self.last_pace = now
        if self.max_busy_s and now - self.busy_since >= self.max_busy_s:
            rest_began = self.clock()
            while True:
                last = self.last or {}
                if max(last.get("core_c") or 0, last.get("memory_c") or 0) <= self.rest_to_c:
                    break
                if self.state == "LOST":
                    raise CardLost("GPU_LOST")
                self.sleep(self.fast_interval_s)
            self.busy_rests += 1
            self.power_rest_s += self.clock() - rest_began
            self.busy_since = self.last_pace = self.clock()
        if self.yield_check is not None:
            began_yield = self.clock()
            counted = False
            while self.clock() - began_yield < self.max_yield_s:
                try:
                    busy = bool(self.yield_check())
                except Exception:
                    busy = False
                if not busy:
                    break
                if not counted:
                    self.yields, counted = self.yields + 1, True
                self.sleep(0.5)
            self.yield_s += self.clock() - began_yield if counted else 0.0
        if self.power_budget_w:
            mean = self.mean_power()
            if mean is not None and mean > self.power_budget_w:
                rest = min(10.0, (mean / self.power_budget_w - 1.0) * self.power_window_s / 3)
                self.sleep(rest)
                self.power_rest_s += rest
        return waited

    def summary(self):
        return {"max_core_c": self.max_core_c, "max_memory_c": self.max_memory_c, "max_power_w": self.max_power_w,
                "hot_events": self.hot_events, "paused_s": round(self.hot_seconds, 1), "power_rest_s": round(self.power_rest_s, 1),
                "busy_rests": self.busy_rests, "power_budget_w": self.power_budget_w, "max_busy_s": self.max_busy_s,
                "speech_yields": self.yields, "speech_yield_s": round(self.yield_s, 1),
                "limits": {"core": [self.limit_c, self.resume_c],
                "memory": [self.memory_limit_c, self.memory_resume_c]}}

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
