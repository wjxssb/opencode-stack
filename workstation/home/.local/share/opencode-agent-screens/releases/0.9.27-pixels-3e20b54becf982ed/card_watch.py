"""Whether someone looks at a card now (2026-11-29, the user: the card hosts should only work while watched). A card is
watched while its control directory's `watched` file was touched within WATCHED_FOR seconds; every way of looking at
a card touches it: the feed when it sends the card's pictures (card, still) or is told a stream of it runs (watching,
the OpenCode Watch's live view), and agent_screens.py while the card has the stage in a view someone has open (the
Agent 屏幕 window, the terminal's full view). The hosts copy pixels only while their card is watched; unwatched, once
in UNWATCHED_LOOK seconds, so a viewer who comes finds a recent picture and a fresh one a moment later."""
import os
import time
from pathlib import Path

WATCHED_FOR = 5.0               # touched this recently: watched (viewers touch at least every 2 s)
UNWATCHED_LOOK = 30.0           # a card nobody looks at is refreshed this often
TOUCH_EVERY = 1.0               # a viewer touches at most this often (one write a second per card at most)
NAME = "watched"
REFRESHED = "refreshed"         # the host drew a fresh picture (its mtime): stamped at most every REFRESH_STAMP seconds
REFRESH_STAMP = 0.5             # ...and always on the first picture after someone started watching
STALE = 2.5                     # a picture older than this is not given out before the host's fresh one (up to FIRST_MAX)
FIRST_MAX = 2.0


def mark(directory):
    """Someone looks at this card now (its control directory). Never raises."""
    path = Path(directory) / NAME
    try:
        if time.time() - path.stat().st_mtime < TOUCH_EVERY:
            return
    except OSError:
        pass
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        os.utime(path)
    except OSError:
        pass


def watched(directory, now=None):
    """Whether someone looked at this card within WATCHED_FOR seconds."""
    try:
        return (now if now is not None else time.time()) - (Path(directory) / NAME).stat().st_mtime < WATCHED_FOR
    except OSError:
        return False


def stamp_refresh(directory, captured):
    """The host drew the card from a capture that began at `captured` (epoch seconds): the stamp is that time, so a
    request waits for a capture begun after it (not one under way when it came). Never raises."""
    path = Path(directory) / REFRESHED
    temp = path.with_name(f".{REFRESHED}.{os.getpid()}")
    try:
        # Published whole: a reader sees the old stamp or this one, never a file just made (its own time).
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        os.utime(temp, (captured, captured))
        os.replace(temp, path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass


def refreshed(directory):
    """When the capture of the host's last fresh picture began (epoch seconds; 0.0 never)."""
    try:
        return (Path(directory) / REFRESHED).stat().st_mtime
    except OSError:
        return 0.0


def await_fresh(directory, asked, sleep=time.sleep, strict=False, within=FIRST_MAX):
    """Before a picture is given out or input checked against one: when the host's last fresh picture began more than
    STALE before `asked` (the request's time), or always when `strict` (the card was not watched until this request: its
    picture may be from before a change), wait (up to FIRST_MAX) for a capture begun at or after `asked`. True when the
    picture is fresh in that sense. `within`: what is left of the asker's own time, if less than FIRST_MAX."""
    if not strict and asked - refreshed(directory) < STALE:
        return True
    deadline = time.time() + max(0.0, min(FIRST_MAX, within))
    while time.time() < deadline:
        if refreshed(directory) >= asked:
            return True
        sleep(0.05)
    return False
