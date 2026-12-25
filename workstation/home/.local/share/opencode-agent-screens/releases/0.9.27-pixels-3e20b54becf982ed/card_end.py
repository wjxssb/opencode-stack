#!/usr/bin/env python3
"""Closing an agent's card ends what it shows (2026-11-30).

The user, after closing a watch emulator's card in the side panel while the emulator went on running: "明明我在实际的侧栏把它
关掉，但是它实际上一直还在后台挂着，一直占用资源，根本关不掉 … 侧栏关闭就是关闭". Until then an agent's card was only put
away in that panel, and the feed refused to close it (NOT_YOURS). Now the feed's {"op": "close", "card", "force"?} closes
an agent's card too, and what is behind it ends:

  - a program's window (an emulator, GIMP's screen, a browser a tool drives, anything an agent's command started): asked
    to close as its own close button asks; once its window is gone the program has END_WAIT to end by itself (an
    emulator saves its state), then it is ended (TERM, then KILL). A program that still shows another window, or that
    is not one an agent started (a shared browser, whose page was the card), only loses this window;
  - a device's card (device_host.py): its host ends; an emulator behind it is ended too (adb emu kill) when an agent's
    command started it (emulator_owner: one the user started, which an agent only reached with adb, runs on);
  - 「Blender 后台」: the running Blender work of its session ends (as blender_job cancel does it: the job's scope
    stopped, else its process group), and the card stays closed until new work starts.

A program that asks something before it closes (unsaved work) keeps its window and the answer says `asks`; closed again,
or with `force`, it is ended. The answer says `ended`: whether nothing of it runs any more.

Only processes of this user, never this process or one it runs under. Nothing here runs on its own: the feed calls it.
"""
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import started_by

END_WAIT = 8.0                  # after its window went, a program may take this long to end by itself
TERM_WAIT = 3.0                 # after TERM, before KILL
FORCE_WAIT = 1.5                # with force: how long its own close button is given
ADB_TIMEOUT = 6.0
STARTED_SLACK = 15.0            # a recorded start and the process's own may differ this much (the record is written around it)


def process_start(pid):
    try:
        fields = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19]) if fields[0] not in "ZX" else None
    except (OSError, ValueError, IndexError, TypeError):
        return None


def running(pid, start):
    return start is not None and process_start(pid) == start


def ancestors(pid=None):
    """This process and every one it runs under."""
    out, pid = set(), os.getpid() if pid is None else pid
    while isinstance(pid, int) and pid > 1 and pid not in out:
        out.add(pid)
        pid = started_by._parent(pid)
    return out


def mine(pid):
    """A process of this user, and not this process or one it runs under."""
    if not isinstance(pid, int) or pid <= 1 or pid in ancestors():
        return False
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return False


def endable(pid):
    """Whether this may end the program of a window: mine(), and an agent's command or tool started it (its session is in its
    environment or its starter's)."""
    return mine(pid) and started_by.session_of(pid) is not None


def end_process(pid, start, wait=END_WAIT, *, before_signal=None):
    """Waits `wait` for the process to end by itself, then TERM, then KILL. True when it no longer runs."""
    deadline = time.monotonic() + wait
    while running(pid, start) and time.monotonic() < deadline:
        time.sleep(0.1)
    for sig, grace in ((signal.SIGTERM, TERM_WAIT), (signal.SIGKILL, 1.0)):
        if not running(pid, start):
            return True
        if before_signal is not None:
            # Another window can appear during either grace period. The scan
            # itself can outlive the target process, so check its start again.
            if not before_signal():
                return not running(pid, start)
            if not running(pid, start):
                return True
        try:
            os.kill(pid, sig)
        except OSError:
            pass
        deadline = time.monotonic() + grace
        while running(pid, start) and time.monotonic() < deadline:
            time.sleep(0.05)
    return not running(pid, start)


def end_group_or_process(pid):
    """A Blender job's or scene step's process: its own process group when it leads one (blender_job cancel), else itself."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def emulator_kill(serial, run=subprocess.run):
    """Asks an emulator to end (its console's kill: it saves nothing more and quits)."""
    if not serial.startswith("emulator-"):
        return False
    try:
        return run(["adb", "-s", serial, "emu", "kill"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=ADB_TIMEOUT).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def emulator_owner(serial, run=subprocess.run):
    """Whose a local emulator is, by the process that listens on its console port (emulator-<port>): "agent" when an agent's
    command started it (endable), "other" when it is someone else's (the user's own, another user's), None when that cannot be
    told (nothing listens there that this can see). 2026-12-03, the audit: closing a device card ended any emulator, also one
    the agent had only reached with adb."""
    found = re.fullmatch(r"emulator-(\d{4,5})", serial or "")
    if not found:
        return None
    try:
        done = run(["ss", "-H", "-l", "-t", "-n", "-p", f"sport = :{found.group(1)}"], stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=ADB_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line for line in (done.stdout or "").splitlines() if line.strip()] if done.returncode == 0 else []
    if not lines:
        return None
    pids = {int(pid) for line in lines for pid in re.findall(r"\bpid=(\d+)", line)}
    return "agent" if pids and all(endable(pid) for pid in pids) else "other"


def adb_states(run=subprocess.run):
    """{serial: state} of every device adb lists, whatever its state (device, offline, unauthorized ...); None when adb does not
    answer."""
    try:
        done = run(["adb", "devices"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=ADB_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    states = {}
    for line in done.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            states[parts[0]] = parts[1]
    return states


def device_gone(serial, states=adb_states, wait=END_WAIT):
    """True once adb answers without `serial` in its list (an offline one is not gone, nor one adb says nothing about)."""
    deadline = time.monotonic() + wait
    while True:
        now = states()
        if now is not None and serial not in now:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)


def started_epoch(pid):
    """When process `pid` started, in seconds since the epoch; None when it is not there."""
    try:
        ticks = int(Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, TypeError, StopIteration):
        return None


def started_near(pid, when, slack=STARTED_SLACK):
    """Whether process `pid` is the one a record says was started at `when` (seconds): a number used again by another
    process after the recorded one ended is not (Codex on #71)."""
    began = started_epoch(pid)
    return began is not None and isinstance(when, (int, float)) and abs(began - when) <= slack
