#!/usr/bin/python3
"""opencode-sight-warden: no agent runs a program nobody can see (2026-12-06).

The user, after an agent tried `chromium --headless` to look at its own page while the page it was waiting on sat in no
panel: "根治这种在后台自己打开无头造成的卡死情况。从代码上硬阻止，而不是agent自己约束".

The in-sight plugin (agent-screens server-plugin) reads an agent's command before it runs and refuses what it can see in
the text, and puts shims named like the refused programs first on its PATH. Text and PATH are what a command says, not
what it does: a Python script that launches Playwright (headless unless told otherwise), a bundled
chrome-headless-shell, /usr/bin/chromium --headless by its full path, a script written to a file and run later all go by
them. This service looks at what actually runs instead. Every TICK seconds it reads the processes of this user that are
new since the last pass, and a process that

  - comes from an agent's command: its environment, or that of a process it descends from, carries OPENCODE_SESSION_ID
    (Core gives it to every agent shell command and to nothing else: not to MCP servers, not to the user's own
    terminals; a process the command leaves behind keeps it), and
  - is a program nobody sees: a browser started headless (Chromium's --headless or headless ozone platform, a
    chrome-headless-shell, Firefox's -headless or --screenshot or MOZ_HEADLESS), a screen of its own (Xvfb, Xvnc,
    Xdummy, an X or Wayland server that is not itself a window, a compositor on a headless backend), an emulator or VM without its window,

is ended at once (SIGKILL, with every process it started), and the agent reads why in its command's own output: the
reason is written to the standard error of the agent tool's shell (a pipe or terminal only) before the kill. Asked for its version or help only, a
program is left alone. Each kill is one line of events.jsonl in the state directory.

The agent's own screen (Xvfb :418, opencode-browser-private-display.service) and the agents' Chrome of the web tools
(started by the web adapter, an MCP server) are not agent commands and are never looked at.
"""
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

VERSION = "0.1.2"
TICK = float(os.environ.get("OPENCODE_SIGHT_WARDEN_TICK", "0.15"))
STATE = Path(os.environ.get("OPENCODE_SIGHT_WARDEN_STATE") or Path.home() / ".local/state/opencode-sight-warden")
PROC = Path(os.environ.get("OPENCODE_SIGHT_WARDEN_PROC", "/proc"))
MARK = b"OPENCODE_SESSION_ID="
UID = os.getuid()
YOUNG = 2.0      # seconds a process is judged again after it is first seen (a fork execs its program in that time)
EVENTS_MAX = 1 << 20

CHROMIUM = re.compile(r"^(chrome|chromium|chromium-browser|chromium-freeworld|google-chrome(-stable|-beta|-unstable|-canary)?|"
                      r"msedge|microsoft-edge(-stable|-beta|-dev)?|brave|brave-browser(-stable|-beta|-nightly)?|vivaldi(-bin)?|"
                      r"opera|thorium(-browser)?|ungoogled-chromium|cromite)$")
WINDOWLESS = {"chrome-headless-shell", "headless_shell"}
FIREFOX = re.compile(r"^(firefox|firefox-bin|firefox-esr|firefox-developer-edition|firefox-nightly|librewolf|waterfox|iceweasel)$")
# Xephyr and Xnest are not among them: each is a window on the screen it is started on, and on the agent screen that window is
# a card of the side panel. One started on a screen nobody sees goes with that screen, which is ended. 0.1.1 ended them as
# screens of their own: GIMP's window three times in two minutes while its card was already there, after which GIMP fell back to a
# version without a window (2026-12-23, "beadless调用"), and two sandboxes before it (12-09).
SCREENS = {"Xvfb", "Xvnc", "Xdummy", "Xtigervnc", "Xorg", "X", "Xwayland", "x11vnc", "Xvfb-run"}
COMPOSITORS = {"weston", "sway", "cage", "labwc", "kwin_wayland", "mutter", "gnome-shell", "wayfire", "hyprland", "Hyprland"}
EMULATORS = re.compile(r"^(emulator|emulator64-.*|qemu-system-.*|qemu-kvm)$")
ANSWERS = {"--version", "-version", "--help", "-help", "-h", "-v", "-V"}


# ---- what a process is ---------------------------------------------------------------------------------------------------
def read(pid, name):
    try:
        return (PROC / str(pid) / name).read_bytes()
    except OSError:
        return None


def stat_of(pid):
    """(ppid, start ticks) from /proc/<pid>/stat, or None when it is gone."""
    raw = read(pid, "stat")
    if not raw:
        return None
    try:
        rest = raw[raw.rindex(b")") + 2:].split()
        return int(rest[1]), int(rest[19])
    except (ValueError, IndexError):
        return None


def argv_of(pid):
    raw = read(pid, "cmdline") or b""
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def env_of(pid):
    """The environment it started with; None when it cannot be read (another user's, a privileged launcher)."""
    raw = read(pid, "environ")
    return None if raw is None else raw


def base(word):
    return word.rsplit("/", 1)[-1]


def program_names(pid, argv):
    names = {base(argv[0])} if argv else set()
    try:
        names.add(base(os.readlink(PROC / str(pid) / "exe")).removesuffix(" (deleted)"))
    except OSError:
        pass
    comm = (read(pid, "comm") or b"").decode("utf-8", "replace").strip()
    if comm:
        names.add(comm)
    return names


def unseen(pid, argv, env):
    """Why this process runs out of anyone's sight, in a few words; None when it does not."""
    names = program_names(pid, argv)
    args = argv[1:]
    if len(args) == 1 and args[0] in ANSWERS:
        return None
    flags = set(args)
    environ = env or b""
    if names & WINDOWLESS:
        return "a browser that has no window at all (chrome-headless-shell)"
    if any(CHROMIUM.match(n) for n in names):
        if any(a == "--headless" or a.startswith("--headless=") for a in args) or "--ozone-platform=headless" in flags:
            return "a browser started headless"
        return None
    if any(FIREFOX.match(n) for n in names):
        if flags & {"-headless", "--headless", "--screenshot", "-screenshot"} or b"\0MOZ_HEADLESS=1\0" in b"\0" + environ:
            return "a browser started headless"
        return None
    if names & SCREENS:
        return f"a screen of its own ({sorted(names & SCREENS)[0]}) that no panel shows"
    if names & COMPOSITORS:
        if any(re.match(r"^(--backend=|-B)headless", a) for a in args) or "--headless" in flags or \
                b"\0WLR_BACKENDS=headless" in b"\0" + environ:
            return "a compositor drawing on no screen (headless backend)"
        return None
    if any(EMULATORS.match(n) for n in names):
        if flags & {"-no-window", "-nographic", "-qt-hide-window", "-no-graphic"} or "-vnc" in flags or \
                any(a == "-display" and i + 1 < len(args) and re.match(r"^(none|egl-headless|vnc|dbus)", args[i + 1])
                    for i, a in enumerate(args)):
            return "an emulator or virtual machine without its window"
        return None
    return None


# ---- whose it is -------------------------------------------------------------------------------------------------------
class Origins:
    """Which processes come from an agent's command: cached by (pid, start ticks). Only the session variable, on the
    process or one it descends from, makes a process an agent's (review 1: a rule for processes left behind inside
    opencode.service took OpenCode's own main process, seen while its launcher script execs, for one, and with it every
    MCP server; a process left behind keeps the variable anyway)."""

    def __init__(self):
        self.cache = {}

    def session(self, pid, depth=0, fresh=False):
        """The agent session a process (or one it descends from) belongs to; None for anything else. `fresh`: not from
        the cache for this process itself (a young one may have exec'd with its own environment since)."""
        st = stat_of(pid)
        if st is None:
            return None
        key = (pid, st[1])
        if key in self.cache and not fresh:
            return self.cache[key]
        env = env_of(pid)
        found = None
        if env is not None and (env.startswith(MARK) or b"\0" + MARK in env):
            at = env.find(MARK)
            found = env[at + len(MARK):].split(b"\0", 1)[0].decode("utf-8", "replace") or "?"
        elif depth < 64 and st[0] > 1:
            found = self.session(st[0], depth + 1)
        self.cache[key] = found
        return found

    def marked(self, pid):
        """Whether this process's own environment carries the session variable."""
        env = env_of(pid)
        return env is not None and (env.startswith(MARK) or b"\0" + MARK in env)

    def forget(self, alive):
        self.cache = {k: v for k, v in self.cache.items() if k in alive}


# ---- ending it, and saying why ------------------------------------------------------------------------------------------
def descendants(pid):
    kids = {}
    for entry in PROC.iterdir():
        if entry.name.isdigit():
            st = stat_of(int(entry.name))
            if st:
                kids.setdefault(st[0], []).append(int(entry.name))
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        for child in kids.get(p, []):
            out.append(child)
            todo.append(child)
    return out


def tell(pid, text, origins):
    """The reason, written where the agent reads its command's output: the standard error of the top-most process of
    the line that carries the session variable (the agent tool's shell), and only when that is a pipe or a terminal
    (review 1: never into a file the command redirected to, never into a library's pipe, never onto a standard output
    that may be a protocol stream). Returns the pid written to, or None."""
    top, p, seen = None, pid, 0
    while p and p > 1 and seen < 64:
        if origins.marked(p):
            top = p
        st = stat_of(p)
        p, seen = (st[0] if st else 0), seen + 1
    if top is None:
        return None
    try:
        target = os.readlink(PROC / str(top) / "fd" / "2")
    except OSError:
        return None
    if not target.startswith(("pipe:", "/dev/pts/")):
        return None
    try:
        handle = os.open(PROC / str(top) / "fd" / "2", os.O_WRONLY | os.O_NONBLOCK | os.O_APPEND | os.O_NOCTTY)
        try:
            os.write(handle, text.encode())
        finally:
            os.close(handle)
        return top
    except OSError:
        return None


def message(argv, why):
    shown = " ".join(argv)[:160]
    return (f"\n[in-sight] Ended `{shown}`: {why}. The user could not see it or what you do in it, so it is not allowed to "
            "run, however it was started (a script, a library, a full path). Use the web tools: their pages are tabs of "
            "the side panel. A browser you start yourself must have its window (no --headless): it opens on the agent "
            "screen, in the panel. To look at a file you made, open it with the panel tool.\n")


def log(event):
    try:
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = STATE / "events.jsonl"
        if path.exists() and path.stat().st_size > EVENTS_MAX:
            os.replace(path, STATE / "events.jsonl.1")
        with open(path, "a") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass
    print(json.dumps(event, ensure_ascii=False), flush=True)


def end(pid, argv, why, session, origins, kill=os.kill, dry=False):
    if dry:
        log({"event": "would_end", "ts": time.time(), "pid": pid, "argv": argv[:12], "why": why, "session": session})
        return
    told = tell(pid, message(argv, why), origins)
    victims = [pid] + descendants(pid)
    for victim in victims:
        try:
            kill(victim, signal.SIGKILL)
        except OSError:
            pass
    log({"event": "ended", "ts": time.time(), "pid": pid, "argv": argv[:12], "why": why, "session": session,
         "told": told, "ended": len(victims)})


# ---- the pass ----------------------------------------------------------------------------------------------------------
class Warden:
    """Whose a process is, is settled when it is first seen (a fork carries its parent's environment and line, and a
    process keeps its parent's line however it is reparented later); what it is, is looked at again whenever its command
    line changes (an exec keeps the pid and the start time: `bash -c 'exec chromium --headless'`). Only the processes of
    agents' commands are looked at again, so a pass reads little."""

    def __init__(self, origins=None, kill=os.kill, dry=False):
        self.dry = dry
        self.origins = origins or Origins()
        self.keys = {}        # pid -> (pid, start) as last seen
        self.first = {}       # (pid, start) -> when it was first seen (monotonic)
        self.whose = {}       # (pid, start) -> session of an agent's command, or None
        self.lines = {}       # (pid, start) -> the command line last looked at
        self.kill = kill

    def mine(self, pid):
        try:
            return (PROC / str(pid)).stat().st_uid == UID
        except OSError:
            return False

    def tick(self):
        """One look at the processes; returns the pids ended. A pid seen before is not read again unless it belongs to
        an agent's command (whose start time is checked, against a reused pid): a pass costs a directory listing."""
        ended, pids = [], {int(name) for name in os.listdir(PROC) if name.isdigit()}
        now = time.monotonic()
        for pid in list(self.keys):
            if pid not in pids:
                key = self.keys.pop(pid)
                self.whose.pop(key, None)
                self.lines.pop(key, None)
                self.first.pop(key, None)
        for pid in pids:
            key = self.keys.get(pid)
            if key is not None and self.whose.get(key) is None and now - self.first.get(key, now) > YOUNG:
                continue                              # seen before, not an agent's: never read again
            st = stat_of(pid)
            if st is None:
                continue
            if key != (pid, st[1]):
                if key is not None:                   # the pid was reused
                    self.whose.pop(key, None)
                    self.lines.pop(key, None)
                    self.first.pop(key, None)
                key = self.keys[pid] = (pid, st[1])
                self.first[key] = now
                self.whose[key] = self.origins.session(pid) if pid != os.getpid() and self.mine(pid) else None
            elif self.whose.get(key) is None:         # young and not an agent's yet: it may have exec'd since
                self.whose[key] = self.origins.session(pid, fresh=True) if pid != os.getpid() and self.mine(pid) else None
            session = self.whose[key]
            if session is None:
                continue
            argv = argv_of(pid)
            line = tuple(argv)
            if not argv or self.lines.get(key) == line:
                continue
            self.lines[key] = line
            why = unseen(pid, argv, env_of(pid))
            if why:
                end(pid, argv, why, session, self.origins, self.kill, self.dry)
                ended.append(pid)
        if len(self.origins.cache) > 4 * len(pids) + 1024:
            self.origins.forget(set(self.keys.values()))
        return ended


def main():
    if "--version" in sys.argv[1:]:
        print(VERSION)
        return 0
    warden = Warden(dry="--dry-run" in sys.argv[1:])
    log({"event": "started", "ts": time.time(), "version": VERSION, "tick": TICK, "dry": warden.dry})
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    while not stop:
        try:
            warden.tick()
        except Exception as error:  # noqa: BLE001 - one bad pass never ends the watch
            log({"event": "pass_failed", "ts": time.time(), "error": f"{type(error).__name__}: {error}"[:200]})
        time.sleep(TICK)
    return 0


if __name__ == "__main__":
    sys.exit(main())
