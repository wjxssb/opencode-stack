"""Give freed heap back to the OS (appliance F19, 2026-10-20).

Measured on a cold capture sync of one long session: after Python had freed every object, 282 MiB stayed resident
(glibc keeps the pages; its malloc tunables recover only 50 MiB), and malloc_trim(0) brought it to 70 MiB. In production
the capture process held 1.19 GB after a backfill whose peak was 1.54 GB, the bridge 786 MB, and the gate was
OOM-killed seven times in its 512 MB cgroup. malloc_trim walks free chunks only, so a periodic call is nearly free;
gc.collect() (reference cycles left by parsed pages and tracebacks) runs after heavy capture cycles and every few minutes.
"""
from collections import Counter
import ctypes
import gc
import json
import logging
import signal
import sys
import threading
import time
import types

log = logging.getLogger("engmem.memtrim")
try:
    _libc = ctypes.CDLL("libc.so.6")
except OSError:  # not glibc: nothing to return explicitly
    _libc = None
_state = {"replayed": None, "collected_at": 0.0}
COLLECT_EVERY_S = 300.0


def one_arena():
    """Keep freed memory where the next allocation finds it. Each thread that contends gets an arena of its own, and what it frees stays there: these are
    services whose threads mostly wait on the interpreter's lock, so they gain nothing from that and keep the fragments. M_ARENA_MAX is -8 in malloc.h."""
    if _libc is not None:
        try:
            _libc.mallopt(-8, 1)
        except Exception:
            pass


def long_strings_mapped():
    """A long string gets a mapping of its own, so freeing it leaves no hole in the heap for a small object to pin: these services parse long journal rows all
    day. Not for a model service, whose tensors would fault in afresh on every batch. M_MMAP_THRESHOLD is -3 in malloc.h."""
    if _libc is not None:
        try:
            _libc.mallopt(-3, 65536)
        except Exception:
            pass


def trim(collect=False):
    """Return freed memory to the OS; with `collect`, break reference cycles first."""
    if collect:
        gc.collect()
        _state["collected_at"] = time.monotonic()
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:  # never let housekeeping fail a service
            pass


def after_cycle(stats):
    """After a capture cycle that replayed sessions or ran long: the parsed pages and rows it freed are the bulk."""
    paths = stats.get("capture_paths") or {}
    replayed = paths.get("replayed")
    heavy = replayed != _state["replayed"] or (stats.get("last_cycle_ms") or 0) > 1500
    _state["replayed"] = replayed
    if heavy:
        trim(collect=True)


def start_periodic(seconds=30.0):
    """Trim every `seconds`, with a full collection every COLLECT_EVERY_S; for long-lived request servers."""
    def run():
        while True:
            time.sleep(seconds)
            trim(collect=time.monotonic() - _state["collected_at"] >= COLLECT_EVERY_S)
    threading.Thread(target=run, name="memtrim", daemon=True).start()
    log.info('{"event": "memtrim_started", "seconds": %s}' % seconds)


_NOT_HELD = (types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType, types.MethodType)


def _held_by(root, seen):
    """Bytes reachable from ``root`` and not yet counted."""
    total, stack = 0, [root]
    while stack:
        item = stack.pop()
        if id(item) in seen or isinstance(item, _NOT_HELD):
            continue
        seen.add(id(item))
        total += sys.getsizeof(item, 0)
        stack.extend(gc.get_referents(item))
    return total


def holders(roots, seen=None):
    """{root.attribute: bytes held} of each named object, and of the services it holds, largest first. What two attributes share counts for the first."""
    seen, found = set() if seen is None else seen, {}
    for name, root in roots.items():
        if id(root) in seen:
            continue
        seen.add(id(root))
        for attribute, value in vars(root).items():
            if type(value).__module__.startswith("engmem") and hasattr(value, "__dict__"):
                found.update(holders({f"{name}.{attribute}": value}, seen))
            else:
                found[f"{name}.{attribute}"] = _held_by(value, seen)
    return {name: size for name, size in sorted(found.items(), key=lambda pair: -pair[1])}


def report_on_signal(roots):
    """``kill -USR2`` writes to this service's log what it holds and what the allocator holds it in. On demand only: it walks every object.
    ``roots``: a function giving {name: object}, since a service builds them after it starts."""
    def report():
        gc.collect()
        modules = {name: module for name, module in sys.modules.items() if name.startswith("engmem")}
        held = holders({**roots(), **modules})
        log.warning(json.dumps({"event": "memory_report", "blocks": sys.getallocatedblocks(),
                                "objects": Counter(type(item).__name__ for item in gc.get_objects()).most_common(12),
                                "held_mb": {name: round(size / 1048576, 1) for name, size in held.items() if size >= 1048576}}))
        sys._debugmallocstats()
        if _libc is not None:
            _libc.malloc_stats()
    signal.signal(signal.SIGUSR2, lambda *_: threading.Thread(target=report, name="memory-report", daemon=True).start())
