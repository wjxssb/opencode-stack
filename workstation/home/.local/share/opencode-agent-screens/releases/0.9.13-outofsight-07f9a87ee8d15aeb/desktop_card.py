#!/usr/bin/env python3
"""「整个桌面」: the user's own desktop (:1) as a card of OpenCode's side panel, beside the agent screen's cards, so that the
agent's computer use on it (desktop_act) is seen where the rest of the agent's work is seen, on the panel and on the
OpenCode Watch (2026-11-29, the OpenCode Watch session: the agent operates the whole computer, games and messages
included, and that work shows in the same sidebar as the agent-screen windows).

The card is a view and a stop, never a second way in:
  - desktop_host.py draws the whole desktop, scaled, in a window of the agent screen, and under it the step in progress
    (its why, the program, the action: from the desktop tool's acts.jsonl, which never holds what is typed) and 停止.
  - 停止 does what the user's own mouse or keyboard on the desktop does: the desktop tool stops the step, lets go of
    everything, and takes back what was allowed (its consent per program); the next step asks again. One desktop, one
    停止: a press stops the step of every session that acts on the desktop next (each once), also when it is pressed
    between steps. It is the desktop tool that reads the stop request and decides; nothing here touches the desktop.
  - Nothing else reaches the desktop from here: the feed refuses the card's pointer, keys, text, paste and clipboard
    (VIEW_ONLY), its stills, words and elements (an agent looks at the desktop with desktop_look, under the user's rules
    of what may be shown), and every request an agent makes about it (NOT_FOR_AGENT). It cannot be handed to an agent
    (no control bar), closed (PERMANENT) or recorded (it stays the user's, like every card they own).
  - It is always there: the feed keeps its host running (Keeper), on the live agent screen only.

The desktop tool's files (its source: the desktop work package, branch everything-cu):
  acts.jsonl   ~/.local/state/opencode-desktop/acts.jsonl (or $OPENCODE_DESKTOP_LOG): one row per step,
               {"phase": "begin", "at", "session", "action", "app", "why", "what"} when its hands start and
               {"phase": "end", "at", "session", "action", "app", "what", "did", "outcome", ...} when it ended; rows
               without "phase" are end rows of an older desktop tool.
  stop         $XDG_RUNTIME_DIR/opencode-desktop/stop = {"at": epoch seconds, "session": str | null, "by": "card"},
               written atomically (a file beside it, then renamed), 0600 in a 0700 directory. The desktop tool reads
               "at" (a press after a session first used it, not yet used against a step of that session, stops it);
               "session" (who operated then) is for whoever reads the file, the desktop tool does not go by it
               (branch everything-cu after 5bb1b14).
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

ID = "panel-de5c0001"           # always the same card: the panel's tab and the Watch's stay the one they were
TITLE = "整个桌面"
SIZE = (1280, 764)              # the card's window at first: a 16:9 picture at 1280 and the bar
BAR = 44                        # the bar under the picture, in the card's pixels
STEP_MOST = 900.0               # a begin row this old with no end is not in progress any more (the desktop tool ended)
DONE_SHOWN = 20.0               # the step that ended is shown this long after
SESSION_RECENT = 1800.0         # a stop names the session that operated last if it did so this recently
TAIL = 32 << 10                 # bytes read off the end of acts.jsonl
KEEP_EVERY = 5.0                # how often the keeper looks whether the host runs
KEEP_BACKOFF = (10.0, 300.0)    # a host that would not start is tried again this much later, doubling
WINDOW_WAIT = 20.0
ACTIONS = {"click": "点击", "double_click": "双击", "right_click": "右键点击", "middle_click": "中键点击", "hover": "指向",
           "drag": "拖动", "scroll": "滚动", "type": "输入文字", "key": "按键", "pad": "手柄", "open": "打开", "focus": "切换到"}
VIEW_OPS = ("cards", "card", "stage", "resize", "handover", "desktop_stop", "watching")
CARD_STOP_WHY = "在「整个桌面」卡上按了停止"
HERE = Path(__file__).resolve().parent


def acts_path():
    return Path(os.environ.get("OPENCODE_DESKTOP_LOG") or Path.home() / ".local/state/opencode-desktop/acts.jsonl")


def stop_path():
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "opencode-desktop" / "stop"


def is_desktop(card):
    return card is not None and (card.kind == "desktop" or (card.info or {}).get("kind") == "desktop")


# ---- what the agent does on the desktop ----------------------------------------------------------------------------
def tail_rows(path=None, size=TAIL):
    """The last rows of acts.jsonl, oldest first (a row cut off by where the reading began is left out)."""
    path = Path(path or acts_path())
    try:
        with open(path, "rb") as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(max(0, end - size))
            data = f.read(size)
    except OSError:
        return []
    lines = data.split(b"\n")
    if end > size:
        lines = lines[1:]
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def when(row):
    """A row's time in epoch seconds (its "at": the desktop tool writes local time with its offset), else None."""
    try:
        return datetime.strptime(str(row.get("at")), "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return None


def state(rows=None, now=None):
    """{"running": the begin row of the step in progress or None, "last": the end row of the step that ended last or
    None, "session": who operated last, "at": when}."""
    rows = tail_rows() if rows is None else rows
    now = time.time() if now is None else now
    open_steps, last, last_session, last_at = {}, None, None, None
    for row in rows:
        at = when(row)
        if at is None:
            continue
        session = row.get("session") if isinstance(row.get("session"), str) else ""
        if row.get("phase") == "begin":
            open_steps[session] = (row, at)
        else:
            open_steps.pop(session, None)
            last = (row, at)
        last_session, last_at = session, at
    running = max(((r, a) for r, a in open_steps.values() if now - a < STEP_MOST), key=lambda p: p[1], default=None)
    return {"running": running[0] if running else None, "running_at": running[1] if running else None,
            "last": last[0] if last else None, "last_at": last[1] if last else None,
            "session": last_session, "at": last_at}


def short(text, most):
    text = " ".join(str(text or "").split())
    return text if len(text) <= most else text[:most - 1] + "…"


def action_words(row):
    """What the step does, in words: the program and the action, with the place it is aimed at. Never what is typed (the
    desktop tool does not write it down)."""
    action = str(row.get("action") or "")
    words = ACTIONS.get(action, short(action, 20) or "操作")
    what = short(row.get("what"), 40)
    if action == "key" and isinstance(row.get("key"), str) and row["key"]:
        words += f" {short(row['key'], 30)}"
    elif what:
        words += f"「{what}」"
    app = short(row.get("app"), 30)
    return f"{app} · {words}" if app else words


OUTCOMES = {"done": "", "USER_ACTIVE": "被你停下", "CANCELLED": "取消了"}


def lines(now_state, now=None):
    """(the bar's first line, its second, whether a step is in progress)."""
    now = time.time() if now is None else now
    row = now_state["running"]
    if row is not None:
        why = short(row.get("why"), 120)
        return (why or action_words(row)), (action_words(row) if why else "Agent 正在操作你的桌面"), True
    last = now_state["last"]
    if last is not None and now - (now_state["last_at"] or 0) < DONE_SHOWN:
        outcome = str(last.get("outcome") or "")
        said = OUTCOMES.get(outcome, "没做成" if outcome else "")
        return "上一步" + (f"（{said}）" if said else "") + "：" + action_words(last), "动一下鼠标或键盘、或按停止，Agent 就停", False
    return "Agent 没有在操作你的桌面", "它操作时，这里显示它在做什么；按停止或动一下鼠标键盘就停", False


def activity(now_state, now=None):
    """activity.json for the card's directory: what the panel's list shows as the card's step."""
    first, second, running = lines(now_state, now)
    if running:
        return {"op": f"{first} — {second}"[:120], "ts": now_state["running_at"], "running": True,
                "session": now_state["running"].get("session")}
    if now_state["last"] is not None:
        return {"op": first[:120], "ts": now_state["last_at"], "running": False}
    return {}


# ---- 停止 ----------------------------------------------------------------------------------------------------------
def request_stop(by="card", now_state=None):
    """Ask the desktop tool to stop as the user's own input would: the step in progress stops, and the next step of every
    other session that acts on the desktop; what was allowed is taken back. Written atomically; returns the request (its
    "session" names who operated then)."""
    now = time.time()
    now_state = state() if now_state is None else now_state
    session = None
    if now_state["running"] is not None:
        session = now_state["running"].get("session")
    elif now_state["at"] is not None and now - now_state["at"] < SESSION_RECENT:
        session = now_state["session"]
    record = {"at": now, "session": session if isinstance(session, str) and session else None, "by": by}
    path = stop_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".stop.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(record))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return record


# ---- what the feed lets through ------------------------------------------------------------------------------------
def guard(op, request, card, refused):
    """For a request about the desktop card: None to go on as for any card (the live view, the stage, its size), an
    answer when it is done here (停止), else raises refused(code, words, **facts)."""
    if request.get("by") == "agent":
        raise refused("NOT_FOR_AGENT", "「整个桌面」是你的桌面，只给你看和停止：Agent 用 desktop_look / desktop_act 看和操作桌面，"
                      "按你给每个程序的允许", card=card.id)
    if op == "desktop_stop":
        return stop_answer(card)
    if op == "pointer":
        action = request.get("action", "move")
        if action in ("move", "up"):
            return {"ok": True, "card": card.id, "ignored": True}
        if action in ("down", "click") and (request.get("button", 1) or 1) == 1 and on_stop(card, request):
            return stop_answer(card)
        raise refused("VIEW_ONLY", "「整个桌面」只能看：要停下 Agent 按停止；要自己操作，直接在电脑上操作", card=card.id)
    if op == "close":
        raise refused("PERMANENT", "「整个桌面」一直在这里，不能关", card=card.id)
    if op in VIEW_OPS:
        return None
    raise refused("VIEW_ONLY", "「整个桌面」只能看和停止，不从这里操作、复制或截取", card=card.id)


def stop_rect(card):
    """Where 停止 is on the card's window: (x, y, w, h), as its host says (host.json), else None."""
    try:
        host = json.loads((Path(card.dir) / "host.json").read_text())
        rect = host.get("stop")
        if isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, int) for v in rect):
            return tuple(rect)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def on_stop(card, request):
    try:
        x, y = float(request.get("x")), float(request.get("y"))
    except (TypeError, ValueError, OverflowError):
        return False
    if request.get("unit") == "fraction":
        x, y = x * card.box[2], y * card.box[3]
    rect = stop_rect(card)
    if rect is None:
        return False
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


def stop_answer(card):
    told = request_stop("card")
    try:
        write_json(Path(card.dir) / "stopped.json", told)          # the host shows that it was pressed
    except (OSError, TypeError):
        pass
    return {"ok": True, "card": card.id, "stopped": True, "session": told["session"],
            "said": "已经让 Agent 停下：它的这一步停了，你允许过的要重新问你"}


def write_json(path, record):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(record, ensure_ascii=False))
    os.replace(tmp, path)


def read_json(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ---- always there --------------------------------------------------------------------------------------------------
def enabled(display_name):
    """On the live agent screen, unless switched off (OPENCODE_DESKTOP_CARD=0); elsewhere (a test's) only when asked."""
    flag = os.environ.get("OPENCODE_DESKTOP_CARD", "")
    if flag in ("0", "1"):
        return flag == "1"
    return display_name == ":418"


class Keeper(threading.Thread):
    """Keeps the desktop card's host running: started when the feed starts, started again when it ended, and replaced
    when it is another release's (a go-live). Nothing is started while there is no desktop to show (no X11 session)."""

    def __init__(self, opener, desktop=None):
        super().__init__(daemon=True, name="desktop-card")
        self.opener, self.desktop_of = opener, desktop
        self.stopped, self.wait, self.next_try, self.said = threading.Event(), KEEP_BACKOFF[0], 0.0, None
        self.desktop, self.desktop_read = None, 0.0

    def run(self):
        while not self.stopped.is_set():
            try:
                self.keep()
            except Exception as error:  # noqa: BLE001 - said, and tried again later
                self.say("failed", error=str(error)[:300])
                self.next_try = time.monotonic() + self.wait
                self.wait = min(self.wait * 2, KEEP_BACKOFF[1])
            self.stopped.wait(KEEP_EVERY)

    def stop(self):
        self.stopped.set()

    def say(self, event, **facts):
        """What went wrong, once until it changes, in the feed's log (a start is said in the card's host.log only: the
        feed's log is for faults)."""
        if event == "started":
            self.said = None
            return
        if (event, facts.get("error")) != self.said:
            self.said = (event, facts.get("error"))
            print(json.dumps({"desktop_card": event, **facts}, ensure_ascii=False), file=sys.stderr, flush=True)

    def session(self):
        if self.desktop is None or time.monotonic() - self.desktop_read > 60:
            import card_open
            self.desktop = (self.desktop_of or card_open.desktop_session)() or {}
            self.desktop_read = time.monotonic()
        return self.desktop

    def keep(self):
        from cards import alive, make_card_dir, root_dir, update_card
        directory = root_dir() / ID
        host = read_json(directory / "host.json")
        running = alive(host.get("pid"), host.get("start"))
        if running and host.get("release") == str(HERE):
            self.wait = KEEP_BACKOFF[0]
            return
        if time.monotonic() < self.next_try:
            return
        desktop = self.session()
        if not desktop.get("DISPLAY"):
            self.say("no_desktop")
            self.next_try = time.monotonic() + KEEP_BACKOFF[1]
            return
        if running:                         # another release's: this one's takes its place
            self.say("replacing", release=host.get("release"))
            end(host)
        info = {"kind": "desktop", "title": TITLE, "program": TITLE, "desktop": desktop["DISPLAY"],
                "desktop_auth": desktop.get("XAUTHORITY", ""), "permanent": True, "bar": False,
                "caps": {"maximize": False, "zoom": False}}
        directory = make_card_dir(ID, info)
        if not (directory / "view.json").exists():
            write_json(directory / "view.json", {"size": {"width": SIZE[0], "height": SIZE[1]}, "by": "human-panel",
                                                 "ts": time.time()})
        size = view_size(directory) or SIZE
        opener = self.opener
        line = [sys.executable, "-I", "-B", str(HERE / "desktop_host.py"), "--dir", str(directory),
                "--title", f"{TITLE} · {ID}", "--host-display", opener.display_name, "--host-xauthority", opener.auth or "",
                "--source-display", desktop["DISPLAY"], "--source-xauthority", desktop.get("XAUTHORITY", ""),
                "--width", str(size[0]), "--height", str(size[1])]
        if opener.uses_scopes():
            line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{ID}-{int(time.time())}",
                    "-p", "MemoryMax=2G", "-p", "TimeoutStopSec=10", "--", *line]
        with open(directory / "host.log", "ab") as log:
            if log.tell() > 4 << 20:
                log.truncate(0)
            subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        wid, _ = opener.await_window(lambda w: w.title.endswith(f" · {ID}"), WINDOW_WAIT)
        if wid is None:
            end(read_json(directory / "host.json"))
            raise RuntimeError("the desktop card's window did not come: " + tail(directory / "host.log"))
        opener.tag(wid, ID, directory)
        update_card(directory, shown=time.time(), xid=wid)
        self.wait = KEEP_BACKOFF[0]
        self.say("started", window=wid, desktop=desktop["DISPLAY"])


def view_size(directory):
    size = read_json(Path(directory) / "view.json").get("size")
    if isinstance(size, dict) and isinstance(size.get("width"), int) and isinstance(size.get("height"), int):
        return max(320, min(4096, size["width"])), max(240, min(4096, size["height"]))
    return None


def end(host, seconds=3.0):
    """Ends a host recorded by host.json (pid and start time), waiting a little for it to go."""
    from cards import alive
    pid, start = host.get("pid"), host.get("start")
    if not alive(pid, start):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + seconds
    while alive(pid, start) and time.monotonic() < deadline:
        time.sleep(0.05)


def tail(path, size=600):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - size))
            return f.read(size).decode("utf-8", "replace").strip()
    except OSError:
        return ""
