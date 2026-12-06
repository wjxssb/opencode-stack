"""Health and temperature guard for the GPU the daemon uses.

The V100 here is passively cooled and once stopped answering under sustained
load. The daemon therefore watches it: every 10 s, and every 2 s from 75 °C on,
it asks the driver for the core and memory temperatures and the power draw.

    OK   -> HOT   core at `limit_c` (86 °C) or memory at `memory_limit_c` (84 °C)
                  or above: the GPU model is unloaded, sessions say `GPU_HOT`
    HOT  -> OK    core at `resume_c` (80 °C) and memory at `memory_resume_c`
                  (78 °C) or below: the model is loaded again
    any  -> LOST  when the driver does not answer twice in a row: the worker is
                  ended at once, sessions say `GPU_LOST`, nothing is reloaded
    LOST -> OK    after three good answers in a row

Standard library only. The probe is a command, so tests can script it.
"""
from __future__ import annotations

import asyncio
import subprocess
import time
from typing import Any, Callable

QUERY = "uuid,temperature.gpu,temperature.memory,power.draw"


def default_command() -> list[str]:
    return ["nvidia-smi", f"--query-gpu={QUERY}", "--format=csv,noheader,nounits"]


def parse(output: str, gpu_uuid: str | None) -> dict[str, float | None] | None:
    """One line per GPU: `uuid, core °C, memory °C, watts`. `temp_c` is the hotter
    of the two (kept for logs and older readers); `core_c` and `memory_c` are each
    compared with their own limit."""
    for line in output.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4 or (gpu_uuid and parts[0] != gpu_uuid):
            continue

        def number(text: str) -> float | None:
            try:
                return float(text)
            except ValueError:
                return None

        core, memory = number(parts[1]), number(parts[2])
        temps = [t for t in (core, memory) if t is not None]
        if not temps:
            return None
        return {"temp_c": max(temps), "core_c": core, "memory_c": memory, "power_w": number(parts[3])}
    return None


class CardGuard:
    """Card states OK / HOT / LOST (module docstring). The card's own thresholds on
    this V100: core 83 °C maximum operating, 87 °C slow-down, 90 °C shut-down; memory
    85 °C maximum operating. Defaults: HOT at 86 °C core or 84 °C memory, back at
    80 °C core and 78 °C memory. Sampling every `interval_s` (10 s), and every
    `fast_interval_s` (2 s) while the card is at or above `fast_above_c` (75 °C): it
    climbed about 0.6 °C/s under the heaviest load measured, so 10 s near the limit
    could overshoot towards the slow-down."""

    def __init__(self, gpu_uuid: str | None, log: Any, on_state: Callable[[str], None], limit_c: float = 86.0,
                 resume_c: float = 80.0, interval_s: float = 10.0, command: list[str] | None = None,
                 report_every_s: float = 60.0, memory_limit_c: float | None = 84.0, memory_resume_c: float | None = None,
                 fast_interval_s: float = 2.0, fast_above_c: float = 75.0):
        if resume_c >= limit_c:
            raise ValueError("resume_c must be below limit_c")
        if memory_limit_c is not None:
            memory_resume_c = memory_limit_c - (limit_c - resume_c) if memory_resume_c is None else memory_resume_c
            if memory_resume_c >= memory_limit_c:
                raise ValueError("memory_resume_c must be below memory_limit_c")
        self.gpu_uuid = gpu_uuid
        self.log = log
        self.on_state = on_state
        self.limit_c, self.resume_c, self.interval_s = limit_c, resume_c, interval_s
        self.memory_limit_c, self.memory_resume_c = memory_limit_c, memory_resume_c
        self.fast_interval_s, self.fast_above_c = fast_interval_s, fast_above_c
        self.command = command or default_command()
        self.report_every_s = report_every_s
        self.state = "OK"
        self.last: dict[str, float | None] | None = None
        self.max_temp_c: float | None = None
        self.max_core_c: float | None = None
        self.max_memory_c: float | None = None
        self.memory_watched: bool | None = None   # None until the first reading says whether NVML reports it
        self.probes = 0
        self.ready = asyncio.Event()   # the first probe has been made
        self._wake = asyncio.Event()
        self._good = 0
        self._reported = 0.0

    def read(self) -> dict[str, float | None] | None:
        try:
            done = subprocess.run(self.command, capture_output=True, text=True, timeout=15)
        except (subprocess.TimeoutExpired, OSError):
            return None
        return parse(done.stdout, self.gpu_uuid) if done.returncode == 0 else None

    def poke(self) -> None:
        """Probe now (after a failed decode, say) instead of at the next tick."""
        self._wake.set()

    def next_interval(self) -> float:
        temp = (self.last or {}).get("temp_c")
        if self.state == "HOT" or (temp is not None and temp >= self.fast_above_c):
            return self.fast_interval_s
        return self.interval_s

    def view(self) -> dict[str, Any]:
        last = self.last or {}
        return {"state": self.state, "temp_c": last.get("temp_c"), "core_c": last.get("core_c"),
                "memory_c": last.get("memory_c"), "power_w": last.get("power_w"),
                "limit_c": self.limit_c, "resume_c": self.resume_c,
                "memory_limit_c": self.memory_limit_c if self.memory_watched else None,
                "memory_resume_c": self.memory_resume_c if self.memory_watched else None,
                "interval_s": self.next_interval(), "max_temp_c": self.max_temp_c,
                "max_core_c": self.max_core_c, "max_memory_c": self.max_memory_c}

    def _hot(self, reading: dict[str, float | None]) -> bool:
        core, memory = reading.get("core_c"), reading.get("memory_c")
        if core is None and memory is None:
            core = reading["temp_c"]
        if core is not None and core >= self.limit_c:
            return True
        return bool(self.memory_watched and memory is not None and memory >= self.memory_limit_c)

    def _cool(self, reading: dict[str, float | None]) -> bool:
        core, memory = reading.get("core_c"), reading.get("memory_c")
        if core is None and memory is None:
            core = reading["temp_c"]
        if core is not None and core > self.resume_c:
            return False
        return not (self.memory_watched and memory is not None and memory > self.memory_resume_c)

    def _set(self, state: str, reading: dict[str, float | None] | None) -> None:
        if state == self.state:
            return
        self.state = state
        self.log("gpu_guard", reason={"OK": "GPU_OK", "HOT": "GPU_HOT", "LOST": "GPU_LOST"}[state],
                 temp_c=(reading or {}).get("temp_c"), power_w=(reading or {}).get("power_w"), gpu_uuid=self.gpu_uuid)
        self.on_state(state)

    async def step(self) -> None:
        loop = asyncio.get_running_loop()
        self.probes += 1
        reading = await loop.run_in_executor(None, self.read)
        if reading is None:
            reading = await loop.run_in_executor(None, self.read)  # a slow answer is not a loss
        if reading is None:
            self._good = 0
            self._set("LOST", None)
        else:
            self.last = reading
            if self.memory_watched is None:
                self.memory_watched = self.memory_limit_c is not None and reading.get("memory_c") is not None
            temp = reading["temp_c"]
            peak = lambda old, new: new if old is None else (old if new is None else max(old, new))
            self.max_temp_c = peak(self.max_temp_c, temp)
            self.max_core_c = peak(self.max_core_c, reading.get("core_c"))
            self.max_memory_c = peak(self.max_memory_c, reading.get("memory_c"))
            if self.state == "LOST":
                self._good += 1
                if self._good >= 3:
                    self._set("HOT" if self._hot(reading) else "OK", reading)
            elif self._hot(reading):
                self._set("HOT", reading)
            elif self.state == "HOT" and self._cool(reading):
                self._set("OK", reading)
            if time.monotonic() - self._reported >= self.report_every_s:
                self._reported = time.monotonic()
                self.log("gpu_sample", temp_c=temp, power_w=reading["power_w"], reason="GPU_" + self.state)
        self.ready.set()

    async def run(self) -> None:
        while True:
            await self.step()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.next_interval())
            except asyncio.TimeoutError:
                pass
