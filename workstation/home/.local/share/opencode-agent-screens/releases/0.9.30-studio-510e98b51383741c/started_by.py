#!/usr/bin/env python3
"""Which OpenCode session started a program: the session id OpenCode gives every command of an agent's shell
(OPENCODE_SESSION_ID), read from the program's own environment or from the process that started it.

2026-11-29 (the user: "不能再让 agent 在后台偷偷做、偷偷看、偷偷改，要出现在侧栏"): a window a command opened on the
agent screen (a program started from the shell tool, not by the panel tool) had no session, so no session's side panel
showed it. With its session it is a tab of that session's panel like everything else the agent opened.

Only processes of this user count; a value that is not an OpenCode session id is no answer. Nothing here is written.
"""
import os
import re
from pathlib import Path

SESSION = re.compile(r"ses_[0-9A-Za-z]{8,64}")
DEPTH = 12                      # parents looked at: a GUI program started by a script started by the shell tool
KEY = b"OPENCODE_SESSION_ID="


def _parent(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _start(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _environment_session(pid):
    try:
        if os.stat(f"/proc/{pid}").st_uid != os.getuid():
            return None, False
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None, False
    for item in raw.split(b"\0"):
        if item.startswith(KEY):
            value = item[len(KEY):].decode("ascii", "replace")
            return (value if SESSION.fullmatch(value) else None), True
    return None, True


def session_of(pid, depth=DEPTH):
    """The session that started process `pid` (or one of its parents), or None."""
    seen = set()
    while isinstance(pid, int) and pid > 1 and pid not in seen and len(seen) < depth:
        seen.add(pid)
        value, readable = _environment_session(pid)
        if value or not readable:
            return value
        pid = _parent(pid)
    return None


def descends(pid, root, depth=DEPTH):
    """Whether process `pid` is `root`, or was started by it or by what it started."""
    for _ in range(depth):
        if pid == root or not isinstance(pid, int) or pid <= 1:
            break
        pid = _parent(pid)
    return pid == root


class Cache:
    """session_of per process, kept while that process lives (a pid that comes back is another process)."""

    def __init__(self, size=512):
        self.size, self.known = size, {}

    def __call__(self, pid):
        if not isinstance(pid, int) or pid <= 1:
            return None
        key = (pid, _start(pid))
        if key[1] is None:
            return None
        if key not in self.known:
            if len(self.known) >= self.size:
                self.known.pop(next(iter(self.known)))
            self.known[key] = session_of(pid)
        return self.known[key]
