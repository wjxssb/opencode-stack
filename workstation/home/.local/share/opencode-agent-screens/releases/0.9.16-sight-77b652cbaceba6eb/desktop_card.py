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
  - It comes up when it is wanted (0.9.16, on the live agent screen): while the user looks at it (the panel's tab, the
    Watch's live view, the Agent 屏幕 view) and while the agent works on the desktop, and for SLEEP_AFTER seconds after.
    That the agent is about to work there is said before it does: the in-sight plugin sees the call of desktop_look /
    desktop_act before it runs and tells the feed ({"op": "desktop_wake"}, answered once the card is up; again every 20 s
    while the call is open, also while the desktop tool waits for the user's permission; "desktop_done" when the call
    returned; each call by its own id), so the card is there, says so and follows the desktop from the first moment of the step,
    whether or not anyone has its tab open (tool.json in the card's directory; Codex on wjxssb/opencode-setup#76, round
    3: the live desktop tool writes its row to acts.jsonl only when the step has ended, so a card woken by that row
    missed the step). A row in acts.jsonl wakes it too (a desktop tool this plugin does not see). In between its host does not run and nothing of the user's desktop is on the agent
    screen, where every command of an agent could read it (the audit of 2026-12-03); the feed's list keeps the card,
    asleep, so that the user's tab stays and opening it starts the host. Until 0.9.15 the host ran from the feed's
    start on; OPENCODE_DESKTOP_CARD=1 still keeps it always there (the tests of the card itself run so).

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
  stop-reader  $XDG_RUNTIME_DIR/opencode-desktop/stop-reader = {"pid", "start": its start time in clock ticks}: written by
               a desktop tool that reads `stop`, while it runs (stop_reader); or a file of its own with the same content
               in stop-readers/ beside it, when more than one desktop tool may run (one file would name the last only). The live desktop tool (0.3.x) reads no stop
               request and writes no such file (the audit of 2026-12-03: 停止 said the agent was stopped and nothing
               happened): what a press answers, and what the card shows after it, says which of the two it is.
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
DEMAND_EVERY = 1.0              # ...and how often whether the card is wanted, when it comes up on demand
SLEEP_AFTER = 120.0             # on demand: nobody looked and no step ran on the desktop for this long, and the host ends
WAKE_WAIT = 25.0                # how long a request of the user's waits for the card it woke
TOOL_WAIT = 8.0                 # ...and a desktop tool call, at most, before it goes on (the card comes up in about a second)
TOOL_STALE = 60.0               # a desktop tool call not heard of for this long is over (the plugin tells again every 20 s)
TOOL_CEILING = 3600.0           # ...and one told of for this long is over whatever is said
TOOLS = {"desktop_look": "Agent 正在看你的桌面", "desktop_act": "Agent 正在操作你的桌面（或在等你同意这一步）"}
KEEP_BACKOFF = (10.0, 300.0)    # a host that would not start is tried again this much later, doubling
WINDOW_WAIT = 20.0
ACTIONS = {"desktop_look": "看桌面", "desktop_act": "操作桌面", "click": "点击", "double_click": "双击", "right_click": "右键点击", "middle_click": "中键点击", "hover": "指向",
           "drag": "拖动", "scroll": "滚动", "type": "输入文字", "key": "按键", "pad": "手柄", "open": "打开", "focus": "切换到"}
VIEW_OPS = ("cards", "card", "stage", "resize", "handover", "desktop_stop", "watching")
CARD_STOP_WHY = "在「整个桌面」卡上按了停止"
NOT_FOR_AGENT = "「整个桌面」是你的桌面，只给你看和停止：Agent 用 desktop_look / desktop_act 看和操作桌面，按你给每个程序的允许"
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


# ---- desktop tool calls in progress (told by the in-sight plugin before each runs, while it is open, and after it returned)
# tool.json in the card's directory: {"calls": {call id: {"at", "renewed", "session", "tool"}}}. Each call by its own id:
# the desktop server answers each on a thread of its own, so calls overlap, and one that returns must not end the word of
# another that still acts (Codex on wjxssb/opencode-setup#76, round 4). A call is open while the plugin says so: before
# it runs, then every 20 s while its before/after pair is open (a permission question of the desktop tool may stay open
# 600 s), and it is over when the plugin says done or was not heard of for TOOL_STALE (Core or the plugin ended; the
# plugin itself renews one call for 30 minutes at most). TOOL_CEILING ends one that is renewed for ever.
_TOOLS = threading.Lock()


def _calls(directory, now):
    """The calls of tool.json that are open at `now`."""
    calls = read_json(Path(directory) / "tool.json").get("calls")
    out = {}
    for call, record in (calls.items() if isinstance(calls, dict) else ()):
        if isinstance(record, dict) and isinstance(record.get("at"), (int, float)) and isinstance(record.get("renewed"), (int, float)) \
                and 0 <= now - record["renewed"] < TOOL_STALE and now - record["at"] < TOOL_CEILING:
            out[str(call)] = record
    return out


def _write_calls(directory, calls):
    path = Path(directory) / "tool.json"
    if calls:
        write_json(path, {"calls": calls})
    else:
        try:
            path.unlink()
        except OSError:
            pass


def tool_begins(directory, call, session, tool, now=None):
    """A call of desktop_look / desktop_act starts now, or is still open (told again): written into the card's directory
    for its host. The call's record."""
    now = time.time() if now is None else now
    with _TOOLS:
        calls = _calls(directory, now)
        record = calls.get(call) or {"at": now, "session": session if isinstance(session, str) else None,
                                     "tool": tool if tool in TOOLS else "desktop_act"}
        record["renewed"] = now
        calls[call] = record
        _write_calls(directory, calls)
    return record


def tool_ends(directory, call, now=None):
    """That call returned: only it is taken away."""
    with _TOOLS:
        calls = _calls(directory, time.time() if now is None else now)
        if calls.pop(call, None) is not None or not calls:
            _write_calls(directory, calls)


def tool_running(directory, now=None):
    """The desktop tool call in progress that began first, {"call", "at", "session", "tool", "calls": how many are open};
    None when none is open."""
    calls = _calls(directory, time.time() if now is None else now)
    if not calls:
        return None
    call, record = min(calls.items(), key=lambda item: item[1]["at"])
    return {"call": call, "at": record["at"], "session": record.get("session"), "tool": record.get("tool"), "calls": len(calls)}


def with_tool(now_state, tool):
    """The state with a tool call in progress as its step in progress, when the desktop tool's own rows name none (the
    live one writes a step only once it ended)."""
    if tool is None or now_state["running"] is not None:
        return now_state
    row = {"session": tool.get("session"), "action": tool.get("tool"), "why": TOOLS.get(tool.get("tool"), TOOLS["desktop_act"])}
    return {**now_state, "running": row, "running_at": tool["at"]}


def feed_tool(server, request, begins):
    """The feed's {"op": "desktop_wake" | "desktop_done", "call", "session", "tool"} from the in-sight plugin: the card is
    up and says that the agent is at the desktop before the call runs (answered once it is, or after "wait" seconds at
    most; told again while the call is open, with "renew"), and that call is over when it returned.
    {"ok", "awake", "waited", "open": how many calls are}."""
    from cards import root_dir
    keeper, began = getattr(server, "keeper", None), time.monotonic()
    if keeper is None:
        return {"ok": True, "awake": False, "note": "no desktop card on this screen"}
    directory = root_dir() / ID
    session, tool = request.get("session"), request.get("tool")
    session = session if isinstance(session, str) and len(session) <= 80 else None
    call = request.get("call")
    call = call[:120] if isinstance(call, str) and call else f"{session or ''}:{tool if tool in TOOLS else 'desktop_act'}"
    if not begins:
        tool_ends(directory, call)
        return {"ok": True, "awake": server.deck.cards.get(ID) is not None, "open": len(_calls(directory, time.time()))}
    with server.deck.lock:
        card = server.deck.cards.get(ID)
    if card is None:
        try:
            wait = max(0.0, min(15.0, float(request.get("wait", TOOL_WAIT))))
        except (TypeError, ValueError):
            wait = TOOL_WAIT
        card = keeper.wake(server.deck, wait)
    if directory.is_dir():
        tool_begins(directory, call, session, tool)
    keeper.want()
    return {"ok": True, "awake": card is not None, "waited": round(time.monotonic() - began, 2),
            "open": len(_calls(directory, time.time()))}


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


def stop_reader():
    """Whether a desktop tool that reads the stop request runs now: it says so itself (stop-reader beside the request, the
    process it names is there)."""
    from cards import alive
    folder = stop_path().with_name("stop-readers")          # one file each when several run (two servers, a restart)
    try:
        several = [read_json(path) for path in folder.iterdir()]
    except OSError:
        several = []
    return any(alive(record.get("pid"), record.get("start")) for record in (read_json(stop_path().with_name("stop-reader")), *several))


STOP_READ = ("已经让 Agent 停下", "它这一步停了；你允许过的程序，它要重新问你")
STOP_LEFT = ("停止请求已留给桌面工具", "没有发现在读它的桌面工具：Agent 不一定停。动一下鼠标或键盘，它就停")


def stop_words(reader):
    """What a press on 停止 did, in the card's two lines: with a desktop tool reading the request the step stops; with
    none, the request was only left there, and the user's own mouse or keyboard is what stops the agent."""
    return STOP_READ if reader else STOP_LEFT


# ---- what the feed lets through ------------------------------------------------------------------------------------
def guard(op, request, card, refused):
    """For a request about the desktop card: None to go on as for any card (the live view, the stage, its size), an
    answer when it is done here (停止), else raises refused(code, words, **facts)."""
    if request.get("by") == "agent":
        raise refused("NOT_FOR_AGENT", NOT_FOR_AGENT, card=card.id)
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
    """`card`: None while the card is asleep (the stop is the desktop tool's to read, whether or not the card is up)."""
    now_state = state()
    told = request_stop("card", now_state)
    reader = stop_reader()
    try:
        if card is not None:
            write_json(Path(card.dir) / "stopped.json", {**told, "reader": reader})     # the host shows that it was pressed
    except (OSError, TypeError):
        pass
    # "stopped": the request was made (as before). Whether the agent stops is "reader": a desktop tool that reads the
    # request runs; "running": a step is in progress as far as acts.jsonl tells. The words claim no more than that.
    first, second = stop_words(reader)
    return {"ok": True, "card": card.id if card is not None else ID, "stopped": True, "requested": True, "reader": reader,
            "running": now_state["running"] is not None, "session": told["session"], "said": f"{first}：{second}"}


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
    """On the live agent screen, unless switched off (OPENCODE_DESKTOP_CARD=0); elsewhere (a test's) only when asked
    (1: always there; demand: when it is wanted, as on the live agent screen)."""
    flag = os.environ.get("OPENCODE_DESKTOP_CARD", "")
    if flag in ("0", "1", "demand"):
        return flag != "0"
    return display_name == ":418"


def on_demand():
    """Whether the card comes up only while it is wanted (the user looks at it, the agent works on the desktop): so on
    the live agent screen since 0.9.16. OPENCODE_DESKTOP_CARD=1 keeps it always there."""
    return os.environ.get("OPENCODE_DESKTOP_CARD", "") != "1"


def asleep_record():
    """The card in the feed's list while its host does not run: the same card (its id, its name, the user's, view only),
    hidden, with no window. A request of the user's about it wakes it (Keeper.wake)."""
    from cards import root_dir
    width, height = view_size(root_dir() / ID) or SIZE
    return {"id": ID, "kind": "desktop", "source": "panel", "owner": "user", "title": TITLE, "window_title": TITLE, "xid": None,
            "box": [0, 0, width, height], "size": [width, height], "on_stage": False,
            "holder": {"who": "user", "state": "user", "since": None}, "acting": False, "program": {"name": TITLE},
            "permanent": True, "view_only": True, "hidden": True, "asleep": True}


class Keeper(threading.Thread):
    """Keeps the desktop card's host running: started when the feed starts, started again when it ended, and replaced
    when it is another release's (a go-live). Nothing is started while there is no desktop to show (no X11 session).

    on_demand: the host runs only while the card is wanted (due()): the user asked for it or looks at it, or a step ran
    on the desktop since this keeper began; SLEEP_AFTER seconds after the last of these it is ended, and a host found
    running that nobody wants (the one a feed before 0.9.16 left) is ended too."""

    def __init__(self, opener, desktop=None, on_demand=False):
        super().__init__(daemon=True, name="desktop-card")
        self.opener, self.desktop_of = opener, desktop
        self.stopped, self.wait, self.next_try, self.said = threading.Event(), KEEP_BACKOFF[0], 0.0, None
        self.desktop, self.desktop_read = None, 0.0
        self.on_demand, self.began, self.wanted, self.poke = on_demand, time.time(), None, threading.Event()
        try:
            self.sleep_after = float(os.environ.get("OPENCODE_DESKTOP_CARD_SLEEP") or SLEEP_AFTER)
        except ValueError:
            self.sleep_after = SLEEP_AFTER

    def run(self):
        while not self.stopped.is_set():
            try:
                self.keep()
            except Exception as error:  # noqa: BLE001 - said, and tried again later
                self.say("failed", error=str(error)[:300])
                self.next_try = time.monotonic() + self.wait
                self.wait = min(self.wait * 2, KEEP_BACKOFF[1])
            self.poke.wait(DEMAND_EVERY if self.on_demand else KEEP_EVERY)
            self.poke.clear()

    def stop(self):
        self.stopped.set()
        self.poke.set()

    def want(self):
        """Someone wants the card now."""
        self.wanted = time.monotonic()
        self.poke.set()

    def due(self, directory, now=None, wall=None):
        """On demand: whether the card is wanted now. Someone looks at it (card_watch: the feed's pictures of it, a
        stream, the open Agent 屏幕 view), asked for it (want), or the desktop tool wrote a step since this keeper began;
        and for sleep_after seconds after the last of these."""
        import card_watch
        now = time.monotonic() if now is None else now
        wall = time.time() if wall is None else wall
        if card_watch.watched(directory, wall) or tool_running(directory, wall) is not None:
            self.wanted = now
        idle = now - self.wanted if self.wanted is not None else None
        try:
            stepped = acts_path().stat().st_mtime
        except OSError:
            stepped = 0.0
        if stepped > self.began:
            idle = max(0.0, wall - stepped) if idle is None else min(idle, max(0.0, wall - stepped))
        return idle is not None and idle < self.sleep_after

    def wake(self, deck, wait=WAKE_WAIT):
        """The user asked for the card while it was asleep: it is started, and this waits for it. The card, or None when
        it did not come (no desktop to show, its host would not start)."""
        deadline = time.monotonic() + wait
        while not self.stopped.is_set():
            self.want()
            with deck.lock:
                card = deck.cards.get(ID)
            if card is not None or time.monotonic() > deadline:
                return card
            time.sleep(0.1)
        return None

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
        if self.on_demand and not self.due(directory):
            if running:                     # nobody looks, nothing runs on the desktop: it leaves the agent screen
                end(host)
            return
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
