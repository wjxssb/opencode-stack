#!/usr/bin/env python3
"""An Android device the agent drives with adb, as a card of the session's side panel (2026-11-29).

The user, after an agent had started a watch emulator with -no-window and driven it with adb for an hour while nothing
showed anywhere: "不能再让 agent 在后台偷偷做、偷偷看、偷偷改，要出现在侧栏 … 用户人类也能看到交互的什么样、长得什么样，具体在点击
哪里做什么". So every device an agent's command reaches with adb is shown, live, in that session's panel, with the step
the agent is taking there (点按 (219, 300), 截屏, 运行测试 …) and the place it taps:

  - an emulator whose window is on the agent screen is that window's card: its title names the port
    ("Android Emulator - ocw_round:5554"), cards.py gives it this module's directory (session, steps);
  - any other device (a watch over Wi-Fi adb, an emulator already running without a window) gets a window of its own,
    device_host.py: its screen as a live picture (adb screenrecord, decoded by ffmpeg), the step under it; a press there
    is a tap on the device, a drag a swipe, Esc the back key, so the user can take part where the agent works.

The agent-screens feed is asked by the OpenCode plugin in server-plugin/ ({"op": "device", "session", "command"}) before
each agent command that names adb runs; the feed answers at once and does the slower part (a host, a window) on its own
thread. Android's "show touches" is turned on for the card's time, so every touch the agent's commands make (input,
instrumentation, monkey) is a dot on the device's own screen; the earlier value comes back when the host ends.

Directory: ~/.local/state/opencode-browser-agent/control/device-<10 hex of the serial> (an agent's window: the panel shows it
in the session that card.json names). card.json {"card", "kind": "device", "serial", "session", "title", "program",
"touches_before"}; activity.json {"op", "ts", "tap"?: [x, y], "swipe"?: [x1, y1, x2, y2]} (the step, device pixels);
host.json {"pid", "start", "windows", "release"} while a host shows it.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

HERE = Path(__file__).resolve().parent
ROOT = Path.home() / ".local/state/opencode-browser-agent/control"     # an agent's windows (agent_screens.CONTROL_ROOTS)
SIZE = (520, 640)               # the host's window at first: a watch's square picture and the bar
WINDOW_WAIT = 20.0
ADB_TIMEOUT = 4.0
STEP_SHOWN = 20.0               # cards.py shows a step this long (RECENT there)
EMULATOR_TITLE = re.compile(r"^Android Emulator - (?P<avd>.+):(?P<port>\d{4,5})$")
SESSION = re.compile(r"ses_[0-9A-Za-z]{8,64}")
SERIAL_SAFE = re.compile(r"[A-Za-z0-9._:\-]{3,80}")
_ADB = re.compile(r"(?:^|[\s;|&(`'\"/=])adb(?=$|[\s'\";|&)])")
_SERIALS = (re.compile(r"(?:^|\s)(?:-s|--serial)[\s=]+['\"]?([A-Za-z0-9._:\-]{3,80})"),
            re.compile(r"\bANDROID_SERIAL=['\"]?([A-Za-z0-9._:\-]{3,80})"),
            re.compile(r"\b(emulator-\d{4,5})\b"),
            re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3}:\d{2,5})(?![\w.])"))
_lock = threading.Lock()
_starting = {}


def card_id(serial):
    return "device-" + hashlib.sha256(serial.encode()).hexdigest()[:10]


def root_dir():
    """Where device cards live: an agent's windows' control directories (a test's own with OPENCODE_DEVICE_CARDS)."""
    return Path(os.environ.get("OPENCODE_DEVICE_CARDS") or ROOT)


def dir_for(serial, root=None):
    return Path(root or root_dir()) / card_id(serial)


def serial_of_window(title):
    """The adb serial of an emulator's own window, by its title; None for every other window."""
    found = EMULATOR_TITLE.match(title or "")
    return f"emulator-{found.group('port')}" if found else None


def names_adb(command):
    return bool(_ADB.search(command or ""))


def serials_in(command):
    """The devices a command names (-s, ANDROID_SERIAL, an emulator or Wi-Fi serial anywhere in it: also one kept in a
    variable, A="adb -s emulator-5554"; $A shell …), in the order named."""
    found = []
    for pattern in _SERIALS:
        for match in pattern.finditer(command or ""):
            serial = match.group(1)
            if serial not in found and SERIAL_SAFE.fullmatch(serial):
                found.append(serial)
    return found


def _int(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def steps(command):
    """What an adb command does on the device, in a few words each, with the place of a tap or swipe in device pixels:
    [{"op": str, "tap"?: [x, y], "swipe"?: [x1, y1, x2, y2]}]. What is typed is never repeated (输入文字)."""
    text, out = command or "", []

    def add(op, **extra):
        if not any(s["op"] == op for s in out):
            out.append({"op": op, **extra})

    for m in re.finditer(r"\binput\s+(?:(?:touchscreen|touchpad|rotaryencoder|keyboard|mouse|stylus)\s+)?"
                         r"(tap|swipe|draganddrop|keyevent|text|roll|scroll|press|longpress|motionevent)\b([^;|&\n'\"]*)", text):
        verb, rest = m.group(1), m.group(2).split()
        nums = [_int(x) for x in rest]
        if verb == "tap" and len(nums) >= 2 and None not in nums[:2]:
            add(f"点按 ({nums[0]}, {nums[1]})", tap=nums[:2])
        elif verb in ("swipe", "draganddrop") and len(nums) >= 4 and None not in nums[:4]:
            add(f"滑动 ({nums[0]}, {nums[1]}) → ({nums[2]}, {nums[3]})", swipe=nums[:4])
        elif verb == "keyevent":
            key = (rest[0] if rest else "").removeprefix("KEYCODE_")
            add("按键 " + ({"4": "返回", "BACK": "返回", "3": "主页", "HOME": "主页", "26": "电源", "POWER": "电源"}.get(key, key)
                         if key else "按键"))
        elif verb == "text":
            add("输入文字")
        elif verb in ("roll", "scroll"):
            add("转动表冠" if "rotary" in m.group(0) else "滚动")
        elif verb == "longpress":
            add("长按")
        else:
            add("触摸")
    if re.search(r"\bscreencap\b", text):
        add("截屏")
    if re.search(r"\bscreenrecord\b", text):
        add("录屏")
    if re.search(r"\buiautomator\s+dump\b", text):
        add("读取界面结构")
    m = re.search(r"\bam\s+instrument\b.*?\s([\w.]+/[\w.$]+)", text)
    if m:
        add("运行测试 " + m.group(1))
    m = re.search(r"\bam\s+start(?:-activity)?\b.*?(?:-n\s+)?([\w.]+/[\w.$]+)", text)
    if m:
        add("打开 " + m.group(1))
    m = re.search(r"\bmonkey\s+(?:.*\s)?-p\s+([\w.]+)", text)
    if m:
        add("打开 " + m.group(1))
    m = re.search(r"\bam\s+force-stop\s+([\w.]+)", text)
    if m:
        add("关闭 " + m.group(1))
    m = re.search(r"\binstall(?:-multiple)?\s+(?:-\S+\s+)*([^\s;|&]+\.apk)\b", text)
    if m:
        add("安装 " + os.path.basename(m.group(1)))
    m = re.search(r"\buninstall\s+(?:-\S+\s+)*([\w.]+)", text)
    if m:
        add("卸载 " + m.group(1))
    if re.search(r"\blogcat\b", text):
        add("读取日志")
    if re.search(r"\bdumpsys\b", text):
        add("读取系统状态")
    if re.search(r"\bpull\b", text):
        add("取出文件")
    if re.search(r"\bpush\b", text):
        add("放入文件")
    if not out:
        add("adb 命令")
    return out


def step_line(found):
    """The steps of one command as one line for the card: the first two, and how many more."""
    words = [s["op"] for s in found]
    return " · ".join(words[:2]) + (f" 等 {len(words)} 步" if len(words) > 2 else "")


# ---- the device --------------------------------------------------------------------------------------------------
def adb(serial, *args, timeout=ADB_TIMEOUT):
    """adb for one device: (exit code, output); never raises (no adb, a device that went away)."""
    try:
        done = subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def attached(timeout=ADB_TIMEOUT):
    """The devices adb has, ready ("device" state)."""
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = [line.split() for line in out.splitlines()[1:]]
    return [row[0] for row in rows if len(row) >= 2 and row[1] == "device" and SERIAL_SAFE.fullmatch(row[0])]


def describe(serial):
    """(title, program) for the card: what the user would call the device."""
    if serial.startswith("emulator-"):
        code, name = adb(serial, "emu", "avd", "name")
        name = name.splitlines()[0].strip() if code == 0 and name else ""
        kind = "手表模拟器" if "watch" in adb(serial, "shell", "getprop", "ro.build.characteristics")[1] else "Android 模拟器"
        return (f"{kind} · {name}" if name and name != "OK" else kind), "Android 模拟器"
    model = adb(serial, "shell", "getprop", "ro.product.model")[1] or serial
    market = adb(serial, "shell", "getprop", "ro.product.marketname")[1] or adb(serial, "shell", "getprop", "ro.config.marketing_name")[1]
    watch = "watch" in adb(serial, "shell", "getprop", "ro.build.characteristics")[1]
    label = market or model.replace("_", "-")
    return f"{label} · {'手表' if watch else '设备'}", "Android 手表" if watch else "Android 设备"


def show_touches(serial, on, before=None):
    """Turns Android's "show touches" on (returns the value it had) or back to `before` (returns whether it was put back:
    the saved value is kept until it was, Codex on #69)."""
    if on:
        code, value = adb(serial, "shell", "settings", "get", "system", "show_touches")
        before = value if code == 0 and value in ("0", "1") else "0"
        if before != "1":
            adb(serial, "shell", "settings", "put", "system", "show_touches", "1")
        return before
    if before in ("0", "1"):
        return adb(serial, "shell", "settings", "put", "system", "show_touches", before)[0] == 0
    return True                 # nothing saved: nothing to put back


def read_json(path):
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, value):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(value, f, ensure_ascii=False)
    os.replace(tmp, path)


def prepare(serial, session, root=None):
    """The card's directory with card.json: made on first use, the session the latest agent command's."""
    directory = dir_for(serial, root)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    info = read_json(directory / "card.json")
    fresh = not info.get("title")
    if fresh:
        title, program = describe(serial)
        info = {"card": directory.name, "kind": "device", "serial": serial, "title": title, "program": program,
                "opened": time.time(), "caps": {"maximize": False, "zoom": False}, "private": True}
    if session and info.get("session") != session:
        info["session"] = session
        fresh = True
    if fresh:
        write_json(directory / "card.json", info)
    control = read_json(directory / "control.json")
    if not control:
        write_json(directory / "control.json", {"mode": "agent", "by": "agent", "ts": time.time(), "epoch": 0,
                                                **({"session": session} if session else {})})
    elif session and control.get("session") not in (None, session) and control.get("mode") != "human":
        # Another session works the device now: the card goes with it (cards.holder_of and the panel go by the holder's
        # session first). What the user holds stays theirs (Codex on #69).
        write_json(directory / "control.json", {**control, "session": session, "by": "agent", "ts": time.time()})
    return directory, info


def note_step(directory, found, now=None):
    """activity.json: the step for the card's line (cards.py) and the host's ring."""
    now = time.time() if now is None else now
    record = {"op": step_line(found), "ts": now}
    for item in found:
        for key in ("tap", "swipe"):
            if key in item and key not in record:
                record[key] = item[key]
    write_json(Path(directory) / "activity.json", record)
    return record


def host_running(directory):
    from cards import alive
    host = read_json(Path(directory) / "host.json")
    return alive(host.get("pid"), host.get("start")) and host.get("release") == str(HERE)


GESTURE = "_OPENCODE_GESTURE"         # a ClientMessage to device_host.py's window: data[0] says what becomes of the gesture
CALL_OFF = "_OPENCODE_CALL_OFF"       # ... it is forgotten: the button that comes up next sends nothing to the device


def calls_off(card):
    """Whether the card's host (device_host.py) forgets a gesture when told (GESTURE, CALL_OFF): an older one does not."""
    return bool(read_json(Path(card.dir) / "host.json").get("calls_off")) if getattr(card, "dir", None) else False


def hosted(card):
    """Whether a card is device_host.py's window (it refreshes only while watched, card_watch.py), not an emulator's own."""
    info = getattr(card, "info", None) or {}
    if info.get("kind") != "device" or not getattr(card, "dir", None):
        return False
    return getattr(card, "wid", None) in (read_json(Path(card.dir) / "host.json").get("windows") or [])


def emulator_window(opener, serial):
    port = serial.removeprefix("emulator-") if serial.startswith("emulator-") else None
    if not port:
        return None
    wid, _ = opener.await_window(lambda w: (serial_of_window(w.title) or "") == serial, 0.0)
    return wid


def start_host(opener, serial, directory, info):
    """device_host.py for a device without a window of its own, in a scope of its own; its window tagged as the card."""
    from desktop_card import end
    old = read_json(directory / "host.json")
    end(old)
    size = SIZE
    line = [sys.executable, "-I", "-B", str(HERE / "device_host.py"), "--dir", str(directory), "--serial", serial,
            "--title", f"{info.get('title') or serial} · {directory.name}", "--host-display", opener.display_name,
            "--host-xauthority", opener.auth or "", "--width", str(size[0]), "--height", str(size[1])]
    if opener.uses_scopes():
        line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{directory.name}-{int(time.time())}",
                "-p", "MemoryMax=1G", "-p", "TimeoutStopSec=10", "--", *line]
    with open(directory / "host.log", "ab") as log:
        if log.tell() > 4 << 20:
            log.truncate(0)
        subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    wid, _ = opener.await_window(lambda w: w.title.endswith(f" · {directory.name}"), WINDOW_WAIT)
    if wid is None:
        raise RuntimeError("the device card's window did not come")
    opener.tag(wid, directory.name, directory)
    return wid


def ensure(opener, serial, session, found, root=None):
    """The card of `serial` for `session`, with this command's step; a host started (on another thread) when the device
    shows nowhere else. Returns the card id."""
    directory, info = prepare(serial, session, root)
    note_step(directory, found)
    with _lock:
        if _starting.get(serial, 0) > time.monotonic():
            return directory.name
        _starting[serial] = time.monotonic() + WINDOW_WAIT + 5
    def work():
        try:
            if "touches_before" not in read_json(directory / "card.json"):
                before = show_touches(serial, True)
                current = read_json(directory / "card.json")
                if current:
                    current["touches_before"] = before
                    write_json(directory / "card.json", current)
            if emulator_window(opener, serial) is None and not host_running(directory):
                start_host(opener, serial, directory, read_json(directory / "card.json"))
        except Exception as error:  # noqa: BLE001 - said in the feed's log; the next command tries again
            print(json.dumps({"device_card": "failed", "serial": serial, "error": str(error)[:300]}, ensure_ascii=False),
                  file=sys.stderr, flush=True)
        finally:
            with _lock:
                _starting.pop(serial, None)
    threading.Thread(target=work, daemon=True, name=f"device-{serial}").start()
    return directory.name


def shown(opener, serial, directory):
    """Whether anything shows the device now: a host of any release, or the emulator's own window."""
    from cards import alive
    host = read_json(Path(directory) / "host.json")
    return alive(host.get("pid"), host.get("start")) or emulator_window(opener, serial) is not None


def tidy(opener, root=None, ready=None):
    """Android's "show touches" back as it was for every device nothing shows any more: the card's host puts it back when it
    ends, but an emulator's own window has no host, and a host can end without its cleanup (Codex on #69). The saved
    value stays until it could be put back: a device that is away gets it when it is there again and not shown."""
    done = []
    folder = Path(root or root_dir())
    if not folder.is_dir():
        return done
    ready = attached() if ready is None else ready
    for directory in sorted(folder.glob("device-*")):
        info = read_json(directory / "card.json")
        serial, before = info.get("serial"), info.get("touches_before")
        if before is None or not isinstance(serial, str) or serial not in ready:
            continue
        with _lock:
            if _starting.get(serial, 0) > time.monotonic():
                continue
        if shown(opener, serial, directory):
            continue
        if not show_touches(serial, False, before):
            continue
        current = read_json(directory / "card.json")
        current.pop("touches_before", None)
        write_json(directory / "card.json", current)
        done.append(serial)
    return done


class Janitor(threading.Thread):
    """tidy() every EVERY seconds, while the feed runs."""
    EVERY = 15.0

    def __init__(self, opener):
        super().__init__(daemon=True, name="device-janitor")
        self.opener, self.stopped = opener, threading.Event()

    def run(self):
        while not self.stopped.wait(self.EVERY):
            try:
                tidy(self.opener)
            except Exception as error:  # noqa: BLE001 - said, tried again
                print(json.dumps({"device_card": "tidy_failed", "error": str(error)[:200]}), file=sys.stderr, flush=True)

    def stop(self):
        self.stopped.set()


def handle(request, opener, root=None):
    """The feed's {"op": "device", "session", "command"}: the cards of the devices an agent command is about to use."""
    command = request.get("command")
    session = request.get("session")
    if not isinstance(command, str) or len(command) > 64 << 10:
        return {"ok": False, "error": "BAD_COMMAND"}
    if session is not None and not (isinstance(session, str) and SESSION.fullmatch(session)):
        return {"ok": False, "error": "BAD_SESSION"}
    if not names_adb(command):
        return {"ok": True, "cards": []}
    serials = serials_in(command)
    ready = attached()
    serials = [s for s in serials if s in ready] or ([] if serials else ready)
    if not serials:
        return {"ok": True, "cards": [], "note": "no device attached"}
    found = steps(command)
    return {"ok": True, "cards": [ensure(opener, serial, session, found, root) for serial in serials[:4]], "step": step_line(found)}
