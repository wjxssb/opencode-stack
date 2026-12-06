"""GPU manners and safety for the bake-off.

Manners: look before every run, yield when someone else needs the card, never
touch another process.

Safety (added after the card stopped answering in the middle of a 92-minute
queue on 2026-11-12): the card is passively cooled, so every run
- logs temperature, power and utilisation every 10 s,
- stops when the temperature reaches a limit (exit code 76) and is resumed by
  the queue after a cool-down,
- probes the card between utterance batches and after any failed decode; a
  card that does not answer ends the run and the queue at once (exit code 77)
  with a record, and nothing decoded after the loss is written as a result.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time

GPU_UUID = "GPU-XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX"
OTHER_LIMIT_MIB = 1024
TRAINING_PATH = "/path/to/training-project"
EX_TEMPFAIL = 75   # someone else needs the GPU: wait and retry
EX_HOT = 76        # temperature limit reached: cool down and resume
EX_LOST = 77       # the card does not answer: stop everything
TEMP_LIMIT_C = 86          # core; the card slows down at 87 °C (max operating 83, shut-down 90)
MEMORY_LIMIT_C = 84        # memory; its max operating temperature is 85 °C
REST_TO_C = 75             # cool-down target between runs and after a stop
SAMPLE_S = 10
QUERY = "uuid,temperature.gpu,power.draw,utilization.gpu,memory.used,temperature.memory"


class CardLost(Exception):
    pass


def _smi(args: list[str], timeout: float = 20) -> str | None:
    """Output of nvidia-smi, or None when it fails or hangs (the card is gone)."""
    try:
        done = subprocess.run(["nvidia-smi", *args], capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return done.stdout if done.returncode == 0 else None


def sample() -> dict | None:
    """One reading of the V100, or None when the card does not answer."""
    out = _smi([f"--query-gpu={QUERY}", "--format=csv,noheader,nounits"])
    if out is None:
        return None
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 6 and parts[0] == GPU_UUID:
            def number(text: str) -> float | None:
                try:
                    return float(text)
                except ValueError:
                    return None
            core, memory = number(parts[1]), number(parts[5])
            # `temp_c` is the hotter of the GPU core and its memory: the limit applies to both
            hottest = max([t for t in (core, memory) if t is not None], default=None)
            return {"temp_c": hottest, "power_w": number(parts[2]), "util_pct": number(parts[3]),
                    "mem_mib": number(parts[4]), "core_c": core, "memory_c": memory}
    return None


def healthy() -> bool:
    return sample() is not None


def compute_apps() -> list[tuple[int, int, str]]:
    out = _smi(["--query-compute-apps=gpu_uuid,pid,used_memory,process_name", "--format=csv,noheader,nounits"])
    if out is None:
        raise CardLost("nvidia-smi failed")
    apps = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4 and parts[0] == GPU_UUID:
            apps.append((int(parts[1]), int(parts[2]), parts[3]))
    return apps


def training_running() -> bool:
    """Any process whose command line or working directory is under the user's
    training folder."""
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                cmdline = handle.read().replace(b"\0", b" ").decode("utf-8", "replace")
            cwd = os.readlink(f"/proc/{entry}/cwd")
        except OSError:
            continue
        if "python" in cmdline and (TRAINING_PATH in cmdline or cwd.startswith(TRAINING_PATH)):
            return True
    return False


def busy(own_pids: tuple[int, ...] = ()) -> str | None:
    """A reason not to use the GPU now, or None. Raises CardLost."""
    for pid, used, name in compute_apps():
        if pid not in own_pids and pid != os.getpid() and used > OTHER_LIMIT_MIB:
            return f"pid {pid} holds {used} MiB"
    if training_running():
        return "the training under " + TRAINING_PATH + " is running"
    return None


def own_used_mib() -> int:
    try:
        for pid, used, _name in compute_apps():
            if pid == os.getpid():
                return used
    except CardLost:
        pass
    return 0


def total_used_mib() -> int:
    reading = sample()
    return int(reading["mem_mib"]) if reading and reading["mem_mib"] is not None else -1


class Guard(threading.Thread):
    """Samples the card every `interval` seconds into a CSV log and raises two
    flags the run checks before every decode: `hot` and `lost`."""

    def __init__(self, log_path: str, label: str, limit_c: float = TEMP_LIMIT_C, interval: float = SAMPLE_S):
        super().__init__(daemon=True)
        self.log_path = log_path
        self.label = label
        self.limit_c = limit_c
        self.interval = interval
        self.hot = False
        self.lost = False
        self.max_temp_c: float | None = None
        self.max_power_w: float | None = None
        self.last: dict | None = None
        self.samples = 0
        self._stop_event = threading.Event()
        new = not os.path.exists(log_path)
        self._log = open(log_path, "a", encoding="utf-8")
        if new:
            self._log.write("utc,label,temp_c,power_w,util_pct,mem_mib,core_c,memory_c,note\n")

    def read_once(self, note: str = "") -> dict | None:
        reading = sample()
        if reading is None:
            reading = sample()  # one retry, so a single slow answer is not called a loss
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if reading is None:
            self.lost = True
            self._log.write(f"{stamp},{self.label},,,,,,,CARD_LOST\n")
        else:
            self.samples += 1
            self.last = reading
            temp, power = reading["temp_c"], reading["power_w"]
            if temp is not None:
                self.max_temp_c = temp if self.max_temp_c is None else max(self.max_temp_c, temp)
                core, memory = reading.get("core_c"), reading.get("memory_c")
                if (core if core is not None else temp) >= self.limit_c or (memory is not None and memory >= MEMORY_LIMIT_C):
                    self.hot = True
                    note = (note + " LIMIT").strip()
            if power is not None:
                self.max_power_w = power if self.max_power_w is None else max(self.max_power_w, power)
            self._log.write(f"{stamp},{self.label},{temp},{power},{reading['util_pct']},{reading['mem_mib']},"
                            f"{reading.get('core_c')},{reading.get('memory_c')},{note}\n")
        self._log.flush()
        return reading

    def run(self) -> None:
        while not self._stop_event.is_set():
            reading = self.read_once()
            fast = reading is not None and reading["temp_c"] is not None and reading["temp_c"] >= 75
            self._stop_event.wait(min(self.interval, 2.0) if fast else self.interval)

    def stop(self) -> None:
        self._stop_event.set()

    def summary(self) -> dict:
        return {"limit_c": self.limit_c, "max_temp_c": self.max_temp_c, "max_power_w": self.max_power_w,
                "samples": self.samples, "hot": self.hot, "lost": self.lost, "log": self.log_path}


def wait_cool(target_c: float, timeout_s: float, log_path: str | None = None, label: str = "cooldown") -> tuple[bool, float | None]:
    """Wait until the card is at or below `target_c`. Returns (reached, last
    temperature). Raises CardLost when the card stops answering."""
    began = time.monotonic()
    log = open(log_path, "a", encoding="utf-8") if log_path else None
    try:
        while True:
            reading = sample() or sample()
            if reading is None:
                raise CardLost("nvidia-smi failed during cool-down")
            temp = reading["temp_c"]
            if log:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                log.write(f"{stamp},{label},{temp},{reading['power_w']},{reading['util_pct']},{reading['mem_mib']},"
                          f"{reading.get('core_c')},{reading.get('memory_c')},\n")
                log.flush()
            if temp is not None and temp <= target_c:
                return True, temp
            if time.monotonic() - began > timeout_s:
                return False, temp
            time.sleep(SAMPLE_S)
    finally:
        if log:
            log.close()


if __name__ == "__main__":
    # `python -m eval.gpu cool TARGET TIMEOUT LOG` for the queue script; exit 0 cool, 1 still warm, 77 lost
    import sys

    if len(sys.argv) >= 2 and sys.argv[1] == "cool":
        try:
            reached, temp = wait_cool(float(sys.argv[2]), float(sys.argv[3]), sys.argv[4] if len(sys.argv) > 4 else None)
        except CardLost:
            print("card lost")
            sys.exit(EX_LOST)
        print(f"{'cool' if reached else 'still warm'} at {temp} C")
        sys.exit(0 if reached else 1)
    reading = sample()
    print(reading)
    sys.exit(0 if reading else EX_LOST)
