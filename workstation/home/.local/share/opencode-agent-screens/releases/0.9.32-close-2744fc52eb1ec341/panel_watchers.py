#!/usr/bin/env python3
"""Which sessions an OpenCode side panel shows now: written by the feed when a panel asks for the cards (screen_feed.py, op
"cards" with "sessions"), read by agent_screens.py before it opens the Agent 屏幕 window on the user's desktop.

2026-11-30, the user: "桌面…非必须就不桌面，除非确实需要桌面进行展示". An agent's new window is a card of its session's side
panel; while a panel shows that session, the window is in sight there and the desktop is left alone. The desktop view still
comes up for a window no panel shows (a session run without a terminal window, no OpenCode open at all).

One small JSON file in the service's runtime directory: {"<session id>" | "": when the long poll a panel last asked with ends,
epoch seconds}; "" is a panel that shows no session (OpenCode's home screen). A panel is there until GRACE after that: one
that quit or turned to another session drops out within seconds, and the windows left to it get the desktop view then
(Waiting). Written atomically, this user only.
"""
import fcntl
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

WAIT = 20.0                  # how long a panel's long poll waits (WAIT in the TUI's workbench/cards/feed.ts)
MAX_WAIT = 30.0              # the longest the feed lets one wait (cards.py Deck.listing)
GRACE = 5.0                  # a panel asks again this soon after its long poll ended; this long without a word it is gone
FRESH = WAIT + GRACE         # a panel that waits as the TUI does: gone this long after it last asked
KEEP = 600.0                 # older entries are dropped when the file is written
# A new agent window waits this long for a panel to show its session before the desktop view comes up for it. A panel's
# long poll in flight still carries the sessions it showed when it asked: a session just started from the home screen or
# just turned to, or a subagent begun during the poll, is not in panels.json yet. The new window's card ends that poll at
# once (cards.py Deck.publish -> listing), and the TUI asks again straight away with the sessions it shows now
# (workbench/cards/feed.ts loop), so the file has them within about a second (2026-11-30).
GRACE_NEW_WINDOW_S = 2.5
SESSION = re.compile(r"ses_[0-9A-Za-z]{8,64}")
# The feed answers every panel on its own thread (ThreadingMixIn): the whole read, change and write is one step, in this
# process (the lock) and across processes (flock on a lock file beside it), each write through its own temporary file
# (Codex on wjxssb/opencode-setup#73: eight panels at once lost entries and raised FileNotFoundError).
_LOCK = threading.Lock()


def default_path():
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "opencode-agent-screens" / "panels.json"


def present_path():
    return default_path().with_name("present.json")


def read(path=None):
    try:
        value = json.loads(Path(path or default_path()).read_text())
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in value.items() if isinstance(k, str) and isinstance(v, (int, float))} if isinstance(value, dict) else {}


def _write_keys(keys, path, due, now):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _LOCK:
        lock = os.open(path.with_name(f".{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = {k: v for k, v in read(path).items() if now - v < KEEP}
            value.update({k: max(due, value.get(k, 0.0)) for k in keys})
            fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(value, fh)
                os.replace(temp, path)
            except BaseException:
                try: os.unlink(temp)
                except OSError: pass
                raise
        finally:
            os.close(lock)


def note(sessions, path=None, now=None, wait=WAIT, present=None, present_file=None):
    """A panel asked for the cards while it shows these sessions (none: the home screen), waiting up to `wait` seconds.
    `present`, if given, lists sessions open in that OpenCode window even when its panel is closed."""
    path, now = Path(path or default_path()), time.time() if now is None else now
    try:
        due = now + max(0.0, min(MAX_WAIT, float(wait or 0)))
    except (TypeError, ValueError):
        due = now
    keys = sorted({s for s in sessions if isinstance(s, str) and SESSION.fullmatch(s)}) or [""]
    _write_keys(keys, path, due, now)
    if present is not None:
        present_keys = sorted({s for s in present if isinstance(s, str) and SESSION.fullmatch(s)})
        if present_keys:
            _write_keys(present_keys, Path(present_file or present_path()), due, now)


def watched(path=None, now=None):
    """The sessions a panel shows now, with "" when any panel is there at all."""
    now = time.time() if now is None else now
    fresh = {k for k, v in read(path).items() if now - v < GRACE}
    return fresh | ({""} if fresh else set())


def present(path=None, now=None):
    """Sessions whose OpenCode window is open right now, whether its side panel is open or closed."""
    now = time.time() if now is None else now
    return {k for k, v in read(path or present_path()).items() if k and now - v < GRACE}


def in_sight(session, watching):
    """Whether a new window of `session` is in sight in a side panel: a panel shows that session. A window whose session is
    not known (None) is a card of no session's panel, so in sight in none: it gets the desktop view (review 2026-11-30)."""
    return bool(session) and session in watching


UNSEEN_FRESH = 60.0          # an unseen.json this old says nothing (the service that wrote it is gone)


def unseen_path():
    return default_path().with_name("unseen.json")


def write_unseen(sessions, why, again, path=None, now=None, in_panel=()):
    """Which sessions have agent windows nobody sees now ({session or "": [windows]}): the Agent 屏幕 view is shut and no
    side panel shows them. For the in-sight plugin, which says so in the result of that session's next shell command
    (server-plugin/server.js toolAfter). No file while there is none."""
    path, now = Path(path or unseen_path()), time.time() if now is None else now
    if not sessions:
        try:
            path.unlink()
        except OSError:
            pass
        return
    record = {"at": now, "why": why, "again": again, "sessions": {s: {"windows": len(w)} for s, w in sessions.items()},
              **({"in_panel": sorted(in_panel)} if in_panel else {})}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(record, fh)
        os.replace(temp, path)
    except BaseException:
        try: os.unlink(temp)
        except OSError: pass
        raise


def card_session(directory):
    """The session a card directory's card.json names, or None (as cards.py's session_for reads it)."""
    if not directory:
        return None
    try:
        info = json.loads((Path(directory) / "card.json").read_text())
    except (OSError, ValueError):
        return None
    value = info.get("session") if isinstance(info, dict) else None
    return value if isinstance(value, str) and SESSION.fullmatch(value) else None


def window_session(directories, pids, started_by):
    """The session of an agent window, the way cards.py's session_for finds it: what the card.json of its control directory
    says first (a tagged window, the agents' Chrome pages, a window with a control bar), else the session of the command
    that started its process (`pids`: _NET_WM_PID, then the X client's pid; callables are asked only when needed)."""
    for directory in directories:
        directory = directory() if callable(directory) else directory
        session = card_session(directory)
        if session:
            return session
    for pid in pids:
        pid = pid() if callable(pid) else pid
        session = started_by(pid) if isinstance(pid, int) else None
        if session:
            return session
    return None


class Waiting:
    """Agent windows left to a side panel (no desktop view for them), looked at again on every pass: once the panel that
    showed a window's session is gone (the TUI quit, turned to another session) the window is a card nobody sees, and the
    desktop view comes up for it then (review 2026-11-30: they used to be "known" for good). A new window no panel shows
    yet waits up to `grace` seconds for one to (GRACE_NEW_WINDOW_S), while any panel is open; with none open at all, or
    once it was in sight in one, it waits no more."""

    def __init__(self, grace=GRACE_NEW_WINDOW_S):
        self.grace = grace
        self.sessions = {}          # window -> its session (as found when it came)
        self.came = {}              # window -> when it came, while no panel has shown it yet
        self.pending = set()        # windows no panel shows yet, in their grace (after the last check)
        self.quiet = set()          # windows the view itself showed before the user closed it: told, never shown again

    def __contains__(self, wid):
        return wid in self.sessions

    def clear(self):
        self.sessions, self.came, self.pending, self.quiet = {}, {}, set(), set()

    def forget(self, wid):
        """A window whose id the X server gave to a later one: what was found for it holds nothing for the new one
        (Claude review on #73, round 16: a page of another session was judged by the closed one's panel)."""
        self.sessions.pop(wid, None)
        self.came.pop(wid, None)
        self.pending.discard(wid)
        self.quiet.discard(wid)

    def keep(self, new, present, session_of, now=None, quiet=(), watching=(), open_panels=()):
        """While the desktop view is not shown: `new` and already-present windows are kept so unseen.json / panel checks
        track them cleanly. `quiet`: windows the view was showing when the user closed it (kept so the session is told
        nobody sees them, Codex on #76 round 15)."""
        now = time.monotonic() if now is None else now
        self.sessions = {wid: s for wid, s in self.sessions.items() if wid in present}
        self.came = {wid: t for wid, t in self.came.items() if wid in self.sessions}
        self.pending = set()
        self.quiet &= set(self.sessions)
        for wid in new:
            if wid not in self.sessions:
                self.sessions[wid] = session_of(wid)
                self.came[wid] = now
            if wid in quiet:
                self.quiet.add(wid)
        for wid, session in self.sessions.items():
            if in_sight(session, watching):
                self.came.pop(wid, None)
            elif session and (watching or session in open_panels) and wid in self.came and now - self.came[wid] < self.grace:
                self.pending.add(wid)

    def unseen(self, watching):
        """{session or "": [windows]} of the windows kept here that no side panel shows now."""
        out = {}
        for wid, session in self.sessions.items():
            if not in_sight(session, watching):
                out.setdefault(session or "", []).append(wid)
        return out

    def check(self, new, present, session_of, watching, now=None):
        """Whether the desktop view must come up now, for the `new` windows and those left to a panel before (`present`:
        the agent windows there are now). When not, the new ones are kept here; when so, nothing is kept (the view shows
        them all)."""
        now = time.monotonic() if now is None else now
        self.sessions = {wid: s for wid, s in self.sessions.items() if wid in present}
        self.came = {wid: t for wid, t in self.came.items() if wid in self.sessions}
        for wid in new:
            if wid not in self.sessions:
                self.sessions[wid] = session_of(wid)
                self.came[wid] = now
        self.pending = set()
        self.quiet &= set(self.sessions)
        for wid, session in self.sessions.items():
            if wid in self.quiet:
                continue                            # the view showed it already; it is told, not shown again
            if in_sight(session, watching):
                self.came.pop(wid, None)            # a panel showed it: from now on it waits for nothing
            elif session and watching and wid in self.came and now - self.came[wid] < self.grace:
                self.pending.add(wid)               # a panel is open and may not have said yet that it shows this one
            else:
                self.clear()
                return True
        return False
