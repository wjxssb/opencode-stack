#!/usr/bin/python3
"""The stage of the agent screen (2026-11-10): which agent window is shown large, and what the side panel asks for.

The user: windows "一直在重叠 覆盖 压缩，要求能无限并发多任务，都不影响 … 旁边有侧栏，能显示各个窗口的缩小画面 … 能手动点叉
关闭 … 能滚动浏览，然后点击切换放大到这个观察". So every agent window has the whole stage (the screen beside the side
panel) whatever the number of windows, one of them is on the stage and the others keep working behind a curtain
(agent_screens.py), and the side panel (side_panel.py) shows a small live picture of each: a click puts that window on
the stage, × closes it.

Two files next to the screen settings, each with one writer:
  stage.json   agent_screens.py: {"selected": window id | null, "by": "user" | "agent" | "auto", "reason", "ts",
               "follow_new": bool, "handled": seq of the last panel request acted on,
               "cards": [{"wid", "title", "session": its control directory | null}, ...] in the order they appeared}
  panel.json   side_panel.py, and screen_feed.py for OpenCode's side panel (one at a time: panel.json.lock): {"seq": n,
               "requests": [{"seq", "ts", "action": "select" | "close" | "follow_new", "wid"?, "value"?, "by"?:
               "agent", "reason"?}, ...]} (the last KEEP requests). A "select" by an agent is a wish: it does not take
               the stage from a window the user operates.
"""
import fcntl
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import screen_settings  # noqa: E402

KEEP = 20            # requests kept in panel.json
FRESH = 30.0         # a request older than this is not acted on (a window id may belong to another window by then)
AT_IT = 1.5          # this long after the user last did something in a window of their own nothing takes it off the stage
DOWN = 60.0          # ... and this long while they hold a button down


def state_path():
    return Path(screen_settings.PATH).with_name("stage.json")


def requests_path():
    return Path(screen_settings.PATH).with_name("panel.json")


def hand_path():
    """Written by screen_feed.py while an agent acts in a window through it: {"wid", "until"}: agent_screens.py leaves
    that window's shield where it is until then."""
    return Path(screen_settings.PATH).with_name("agent-hand.json")


def user_path():
    """Written by screen_feed.py while the user acts in a window of their own through it (OpenCode's side panel):
    {"wid", "ts", "down": a button is held}. They hold that window all the time; it keeps the stage only while they
    are at it."""
    return Path(screen_settings.PATH).with_name("user-hand.json")


def at_it(wid, now, path=None):
    """Whether the user acts in this window of their own right now."""
    return wid is not None and active_user(now, path) == wid


def active_user(now, path=None):
    """The most recent user-hand lease, including while the tiler changes windows."""
    hand = read_json(path or user_path())
    ts = hand.get("ts")
    if isinstance(ts, (int, float)) and 0 <= now - ts < (DOWN if hand.get("down") else AT_IT):
        return hand.get("wid")
    return None


def read_json(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json(path, record):
    """The whole file replaced at once and with the mode of the settings beside it (0600)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(record, ensure_ascii=False))
    os.replace(tmp, path)


def tell_closed(directory, how, now=None):
    """DIR/closed.json, before the window is asked to close: it was the user who closed it. What is behind it ends with its window and
    would take that for a crash: the agent was told that its program had stopped and how to start it again, and opened anew what the
    user had just closed (2026-12-22)."""
    try:
        if os.path.isdir(directory):
            write_json(Path(directory) / "closed.json", {"by": "user", "ts": now if now is not None else time.time(), "how": how})
    except OSError:
        pass                    # its folder went with it: closed all the same


def matches_window(request, wid, frame):
    """Bind to the WM's immediate parent, not a title, client XID alone or the outer decoration."""
    return (type(wid) is int and type(request.get("wid")) is int and request["wid"] == wid
            and type(frame) is int and frame > 0 and type(request.get("window_frame")) is int
            and request["window_frame"] == frame)


def still_managed(display, wid, frame):
    """The stage or feed snapshot may already be old when the WM message is sent."""
    from Xlib.error import BadWindow
    try:
        parent = display.create_resource_object("window", wid).query_tree().parent
    except BadWindow:
        return False
    return (type(frame) is int and frame > 0 and parent and parent.id == frame
            and frame != display.screen().root.id)


def read_state(path=None):
    """The stage as agent_screens.py last wrote it, with defaults for what was never set."""
    value = read_json(path or state_path())
    cards = [c for c in value.get("cards") or [] if isinstance(c, dict) and isinstance(c.get("wid"), int)]
    return {**value, "selected": value.get("selected") if isinstance(value.get("selected"), int) else None,
            "follow_new": value.get("follow_new") is not False,
            "handled": value.get("handled") if isinstance(value.get("handled"), int) else 0, "cards": cards}


def request(action, path=None, now=None, **fields):
    """The side panel asks for something (the user clicked): appended to panel.json with the next seq."""
    path = Path(path or requests_path())
    # Bind callers using the earlier select API at enqueue time. Never infer a frame
    # while consuming a request, when the same client id might mean another window.
    if action == "select" and "window_frame" not in fields:
        rows = read_state(path.with_name("stage.json"))["cards"]
        fields["window_frame"] = next((r.get("window_frame") for r in rows if r["wid"] == fields.get("wid")), None)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(path.with_name(f"{path.name}.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)            # two write it: none may lose the other's request
        current = read_json(path)
        seq = (current.get("seq") if isinstance(current.get("seq"), int) else 0) + 1
        earlier = [r for r in current.get("requests") or [] if isinstance(r, dict)]
        entry = {"seq": seq, "ts": now if now is not None else time.time(), "action": action, **fields}
        write_json(path, {"seq": seq, "requests": (earlier + [entry])[-KEEP:]})
    finally:
        os.close(lock)
    return entry


def pending(handled, now, path=None):
    """Panel requests not acted on yet, oldest first; stale ones are dropped (their seq still counts as handled)."""
    found = [r for r in read_json(path or requests_path()).get("requests") or []
             if isinstance(r, dict) and isinstance(r.get("seq"), int) and r["seq"] > handled]
    found.sort(key=lambda r: r["seq"])
    def fresh(r):
        if not isinstance(r.get("ts"), (int, float)) or not now - r["ts"] < FRESH:
            return False
        limit = r.get("expires")
        return limit is None or isinstance(limit, (int, float)) and now < limit
    return [dict(r, stale=not fresh(r)) for r in found]


def decide(selected, cards, picked=None, wanted=(), new=(), follow_new=True, held=False, recent=()):
    """Which window goes on the stage now: (window id or None, by, reason), or None while it stays as it is.

    cards     the agent windows, in the order they appeared
    picked    the window the user clicked in the side panel: always shown
    wanted    [(window, by, reason)]: an agent asked the user for a step there, or asked for its window to be shown
    new       windows that appeared since the last look (shown when follow_new is on)
    held      the user operates the window on the stage now: nothing but their own click takes it away
    recent    windows that were on the stage before, latest last: where the stage goes back to when its window closes
    """
    cards = list(cards)
    if picked in cards:
        return (picked, "user", "picked in the side panel") if picked != selected else None
    if selected not in cards:
        if not cards:
            return (None, "auto", "no agent window is left") if selected is not None else None
        back = next((wid for wid in reversed(list(recent)) if wid in cards), cards[-1])
        return back, "auto", "the window on the stage closed" if selected is not None else "the first agent window"
    if held:
        return None
    for wid, by, reason in wanted:
        if wid in cards and wid != selected:
            return wid, by, reason
    fresh = [wid for wid in cards if wid in new and wid != selected] if follow_new else []
    if fresh:
        return fresh[-1], "auto", "a new agent window (new windows are shown as they open)"
    return None
