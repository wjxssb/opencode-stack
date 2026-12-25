#!/usr/bin/env python3
"""「Blender 后台」: what Blender does for an agent without its window, as a card of that session's side panel (2026-11-30).

The user: no agent work out of sight. Blender's background work had no window anywhere: the blender plugin's jobs (render,
audit, export, validate, snapshot, identify, gates, diff_check: `blender -b`, ~/.local/share/opencode-blender/jobs/<id>/) and
the scene loop's edits and looks (the `scene` MCP: `blender -b` per step, ~/.local/state/opencode-mission/slim/<session>/).
Both write what this needs, so neither changes: each job's job.json (kind, state, started, ended, output) and log.txt (its
progress: "Sample n/m", "Fra:…"), the session that started it in ledger/<session>.jsonl ({"tool": "blender_job", "op":
"start", "job"}), and the scene loop's child.json while a Blender step runs, its looks/look-NNN.png.

One card per session, opened when that session's Blender work starts and kept (agent windows stay open; the user closes
it, and it comes again only with work started after that): blender_host.py draws the newest picture (a render, a look, a
contact sheet) and the work under it, what runs now first, with its progress and time.

Directory: ~/.local/state/opencode-browser-agent/control/blender-<10 hex of the session> (an agent's window: the panel
shows it in the session card.json names). card.json {"card", "kind": "blender", "session", "title", "closed_at"?};
work.json {"at", "items": [...], "picture"} written by the watcher for the host; host.json while a host shows it.
"""
import hashlib
import contextlib
import fcntl
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import card_end  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = Path.home() / ".local/state/opencode-browser-agent/control"
BLENDER = Path.home() / ".local/share/opencode-blender"
MISSION = Path.home() / ".local/state/opencode-mission/slim"
TITLE = "Blender 后台"
SIZE = (900, 760)
RECENT = 900.0                  # work that ended this long ago is still listed
LEDGER_FRESH = 6 * 3600.0       # ledgers written to this recently are read
TAIL = 64 << 10
SESSION = re.compile(r"ses_[0-9A-Za-z]{8,64}")
KINDS = {"render": "渲染", "audit": "检查画面", "export": "导出", "validate": "校验", "snapshot": "场景快照", "identify": "标识对象",
         "gates": "门检", "diff_check": "对比", "script": "脚本", "apply": "编辑场景", "look": "看效果", "export_look": "导出"}
PROGRESS = re.compile(r"(Sample \d+/\d+|Fra:\d+|Rendering \d+ / \d+ samples|GEOPACK frame \d+ [a-z]+)")
WINDOW_WAIT = 20.0
_lock = threading.Lock()
_session_of = {}                # job id -> session, kept while the feed runs: a job outlives its ledger's freshness
_ended = {}                     # job id -> when it was seen ended long enough ago: its job.json is not read again
LOOKUP_EVERY = 60.0             # a running job whose session is not known yet is looked up in every ledger this often
_looked = {}


def roots():
    """(cards, blender, mission): a test's own with OPENCODE_BLENDER_CARDS / _DATA / _MISSION."""
    return (Path(os.environ.get("OPENCODE_BLENDER_CARDS") or ROOT), Path(os.environ.get("OPENCODE_BLENDER_DATA") or BLENDER),
            Path(os.environ.get("OPENCODE_BLENDER_MISSION") or MISSION))


def card_id(session):
    return "blender-" + hashlib.sha256(session.encode()).hexdigest()[:10]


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


def tail(path, size=TAIL):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - size))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def seconds(value):
    """job.json's times are epoch milliseconds; the scene loop's are ISO strings or epoch seconds."""
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str):
        try:
            from datetime import datetime
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def alive(pid):
    """Whether process `pid` runs: one that ended and only waits to be reaped does not."""
    try:
        os.kill(int(pid), 0)
        state = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state not in ("Z", "X")
    except (OSError, TypeError, ValueError, IndexError):
        return False


def progress(text):
    found = PROGRESS.findall(text or "")
    if not found:
        return None
    last = found[-1]
    m = re.match(r"Sample (\d+)/(\d+)", last) or re.match(r"Rendering (\d+) / (\d+) samples", last)
    if m:
        return f"第 {m.group(1)}/{m.group(2)} 次采样"
    m = re.match(r"Fra:(\d+)", last)
    if m:
        return f"第 {m.group(1)} 帧"
    m = re.match(r"GEOPACK frame (\d+) ([a-z]+)", last)
    return f"第 {m.group(1)} 帧 {m.group(2)}" if m else last


def newest_png(folder):
    try:
        pngs = [p for p in Path(folder).rglob("*.png") if p.is_file()]
    except OSError:
        return None
    return str(max(pngs, key=lambda p: p.stat().st_mtime)) if pngs else None


# ---- what runs, per session -------------------------------------------------------------------------------------------
def job_sessions(blender, now):
    """{job id: session} from the ledgers written to recently."""
    out = {}
    ledger = blender / "ledger"
    try:
        files = [p for p in ledger.glob("ses_*.jsonl") if now - p.stat().st_mtime < LEDGER_FRESH]
    except OSError:
        return out
    for path in files:
        for line in tail(path).splitlines():
            if '"blender_job"' not in line or '"start"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("op") == "start" and isinstance(row.get("job"), str) and SESSION.fullmatch(str(row.get("session"))):
                out[row["job"]] = row["session"]
    return out


def ledger_lookup(blender, job_id):
    """The session of one job, from any ledger however old (a render can run longer than LEDGER_FRESH; Codex on #70)."""
    needle = f'"job":"{job_id}"'
    try:
        ledgers = list((blender / "ledger").glob("ses_*.jsonl"))
    except OSError:
        return None
    for path in ledgers:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if needle in line.replace(" ", "") and '"start"' in line:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if row.get("job") == job_id and SESSION.fullmatch(str(row.get("session"))):
                            return row["session"]
        except OSError:
            continue
    return None


def blender_jobs(blender, now):
    """[(session, item)] for the jobs that run now or ended within RECENT."""
    _session_of.update(job_sessions(blender, now))
    try:
        listed = [p.name for p in (blender / "jobs").iterdir() if p.name.startswith("job-")]
    except OSError:
        listed = []
    items = []
    for job_id in sorted(set(listed) | set(_session_of)):
        if job_id in _ended:
            continue
        job = read_json(blender / "jobs" / job_id / "job.json")
        if not job:
            continue
        if job.get("state") != "RUNNING" and (seconds(job.get("ended")) or seconds(job.get("started")) or 0) < now - RECENT:
            _ended[job_id] = now
            continue
        session = _session_of.get(job_id)
        if session is None and job.get("state") == "RUNNING" and now - _looked.get(job_id, 0) >= LOOKUP_EVERY:
            _looked[job_id] = now
            session = _session_of[job_id] = ledger_lookup(blender, job_id)
        if session is None:
            continue
        started, ended = seconds(job.get("started")), seconds(job.get("ended"))
        running = job.get("state") == "RUNNING" and alive(job.get("pid"))
        if not running and (ended or started or 0) < now - RECENT:
            continue
        output = job.get("output")
        picture = None
        if not running:
            if isinstance(output, str) and output.endswith(".png") and os.path.isfile(output):
                picture = output
            elif isinstance(output, str) and os.path.isdir(output):
                picture = newest_png(output)
            picture = picture or newest_png(blender / "jobs" / job_id)
        items.append((session, {"source": "job", "id": job_id, "kind": job.get("kind"), "what": KINDS.get(job.get("kind"), job.get("kind") or "任务"),
                                "state": "running" if running else str(job.get("state") or "ENDED").lower(), "started": started,
                                "ended": None if running else (ended or None),
                                "progress": progress(tail(job.get("log") or blender / "jobs" / job_id / "log.txt", 4096)) if running else None,
                                "picture": picture}))
    return items


def scene_steps(mission, now):
    """[(session, item)] for the scene loop: the Blender step that runs now, and the newest look."""
    items = []
    try:
        folders = [p for p in mission.iterdir() if SESSION.fullmatch(p.name)]
    except OSError:
        return items
    for folder in folders:
        child = read_json(folder / "child.json")
        if child and alive(child.get("pid")):
            items.append((folder.name, {"source": "scene", "id": str(child.get("tag") or "step"), "kind": child.get("op"),
                                        "what": "场景 · " + KINDS.get(child.get("op"), str(child.get("op") or "步骤")), "state": "running",
                                        "started": seconds(child.get("started")), "ended": None,
                                        "progress": progress(tail(folder / "calls" / f"{child.get('tag')}.log", 4096)), "picture": None}))
        looks = folder / "looks"
        try:
            newest = max(looks.glob("look-*.png"), key=lambda p: p.stat().st_mtime)
        except (OSError, ValueError):
            continue
        at = newest.stat().st_mtime
        if now - at < RECENT:
            items.append((folder.name, {"source": "scene", "id": newest.stem, "kind": "look", "what": "场景 · 看效果",
                                        "state": "succeeded", "started": at, "ended": at, "progress": None, "picture": str(newest)}))
    return items


def by_session(now=None, max_items=8):
    """{session: {"items": [...] (running first, then newest), "picture": newest picture or None}}."""
    now = time.time() if now is None else now
    _, blender, mission = roots()
    grouped = {}
    for session, item in blender_jobs(blender, now) + scene_steps(mission, now):
        grouped.setdefault(session, []).append(item)
    out = {}
    for session, items in grouped.items():
        items.sort(key=lambda i: (i["state"] != "running", -(i.get("ended") or i.get("started") or 0)))
        pictures = [i for i in items if i.get("picture")]
        picture = max(pictures, key=lambda i: i.get("ended") or i.get("started") or 0)["picture"] if pictures else None
        out[session] = {"items": items if max_items is None else items[:max_items], "picture": picture,
                        "running": any(i["state"] == "running" for i in items)}
    return out


# ---- the cards ----------------------------------------------------------------------------------------------------------
def prepare(session, cards=None):
    directory = Path(cards or roots()[0]) / card_id(session)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    info = read_json(directory / "card.json")
    if not info:
        info = {"card": directory.name, "kind": "blender", "session": session, "title": TITLE, "program": "Blender",
                "opened": time.time(), "caps": {"maximize": False, "zoom": False}, "private": True}
        write_json(directory / "card.json", info)
    if not (directory / "control.json").exists():
        write_json(directory / "control.json", {"mode": "agent", "by": "agent", "ts": time.time(), "epoch": 0, "session": session})
    return directory, info


def wanted(info, work):
    """Whether a card is shown for this work: always, unless the user closed it and nothing started since."""
    closed = info.get("closed_at")
    if not isinstance(closed, (int, float)):
        return True
    seen = {tuple(x) for x in info.get("closed_items", []) if isinstance(x, list) and len(x) == 3}
    return any((i.get("started") or 0) > closed and (i.get("source"), i.get("id"), i.get("started")) not in seen
               for i in work["items"])


@contextlib.contextmanager
def card_lock(directory, timeout=2.0):
    """Serialize a host closing with a watcher deciding to start another host."""
    with open(Path(directory) / ".blender.lock", "a") as lock:
        until = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError("Blender card close/start lock is busy")
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def mark_closed(directory, now=None):
    """Remember the actual generations present at close, even if their producer clock is ahead."""
    now = time.time() if now is None else now
    directory = Path(directory)
    with card_lock(directory):
        info = read_json(directory / "card.json")
        if not info:
            raise RuntimeError("Blender card cannot record its close")
        work = by_session(now, max_items=None).get(info.get("session"), {})
        shown = read_json(directory / "work.json")
        if not work and not isinstance(shown.get("items"), list):
            raise RuntimeError("Blender card cannot establish which work was present")
        items = [*work.get("items", []), *(shown.get("items") or [])]
        signatures = [list(key) for key in dict.fromkeys((i.get("source"), i.get("id"), i.get("started")) for i in items)]
        write_json(directory / "card.json", {**info, "closed_at": now, "closed_items": signatures})


def host_running(directory):
    host = read_json(Path(directory) / "host.json")
    from cards import alive as same_process
    return same_process(host.get("pid"), host.get("start"))


def start_host(opener, directory):
    import subprocess
    line = [sys.executable, "-I", "-B", str(HERE / "blender_host.py"), "--dir", str(directory), "--title", f"{TITLE} · {directory.name}",
            "--host-display", opener.display_name, "--host-xauthority", opener.auth or "", "--width", str(SIZE[0]), "--height", str(SIZE[1])]
    if opener.uses_scopes():
        line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{directory.name}-{int(time.time())}",
                "-p", "MemoryMax=1G", "-p", "TimeoutStopSec=10", "--", *line]
    with open(directory / "host.log", "ab") as log:
        if log.tell() > 4 << 20:
            log.truncate(0)
        subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    wid, _ = opener.await_window(lambda w: w.title.endswith(f" · {directory.name}"), WINDOW_WAIT)
    if wid is None:
        raise RuntimeError("the Blender card's window did not come")
    opener.tag(wid, directory.name, directory)
    return wid


def keep(opener, now=None):
    """One pass: work.json for every session with Blender work, and its card's host where one should show it."""
    now = time.time() if now is None else now
    cards = roots()[0]
    started = []
    current = by_session(now)
    # A session whose work ended and aged out (a scene step that finished before any look, the last job older than RECENT)
    # is no longer in the list: its card says so, instead of keeping the last "running" (Codex on #70).
    try:
        known = [d for d in cards.glob("blender-*") if d.is_dir()]
    except OSError:
        known = []
    for directory in known:
        session = read_json(directory / "card.json").get("session")
        if isinstance(session, str) and session not in current:
            work = read_json(directory / "work.json")
            if work.get("running") or work.get("items"):
                write_json(directory / "work.json", {"at": now, "items": [], "picture": work.get("picture"), "running": False})
    for session, work in current.items():
        directory, _ = prepare(session, cards)
        with card_lock(directory):
            # The close may have happened after by_session() ran or prepare() read card.json.
            info = read_json(directory / "card.json")
            write_json(directory / "work.json", {"at": now, **work})
            if wanted(info, work) and not host_running(directory):
                if info.get("closed_at") is not None:
                    info.pop("closed_at", None)
                    info.pop("closed_items", None)
                    write_json(directory / "card.json", info)
                start_host(opener, directory)
                started.append(session)
    return started


def running_work(session, now=None):
    """[(what, pid, unit)] of the session's Blender work that runs now: its jobs and its scene step."""
    now = time.time() if now is None else now
    _, blender, mission = roots()
    _session_of.update(job_sessions(blender, now))
    out = []
    try:
        listed = [p.name for p in (blender / "jobs").iterdir() if p.name.startswith("job-")]
    except OSError:
        listed = []
    for job_id in listed:
        if job_id in _ended:
            continue
        job = read_json(blender / "jobs" / job_id / "job.json")
        if job.get("state") != "RUNNING" or not alive(job.get("pid")):
            continue
        if not card_end.started_near(int(job["pid"]), seconds(job.get("started"))):
            continue                    # a record left over by a runner that ended abruptly: its number is another's now
        owner = _session_of.get(job_id)
        if owner is None:
            owner = _session_of[job_id] = ledger_lookup(blender, job_id)
        if owner == session:
            out.append((job_id, int(job["pid"]), job.get("unit") if isinstance(job.get("unit"), str) else None))
    child = read_json(mission / session / "child.json") if SESSION.fullmatch(session or "") else {}
    if child and alive(child.get("pid")) and card_end.started_near(int(child["pid"]), seconds(child.get("started"))):
        out.append((str(child.get("tag") or "scene"), int(child["pid"]), None))
    return out


UNIT = re.compile(r"[A-Za-z0-9@_.:\-]{1,200}")


def end_work(session, wait=8.0, run=None):
    """Ends the session's running Blender work as blender_job cancel does (its scope stopped, else its process group). True
    when none runs any more after `wait`."""
    import subprocess
    run = run or subprocess.run
    for _, pid, unit in running_work(session):
        if unit and UNIT.fullmatch(unit):
            try:
                run(["systemctl", "--user", "stop", f"{unit}.scope"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=15)
            except (OSError, subprocess.SubprocessError):
                pass
        if alive(pid) and card_end.mine(pid):        # its job.json and the session's ledger say whose it is
            card_end.end_group_or_process(pid)
    deadline = time.monotonic() + wait
    while running_work(session) and time.monotonic() < deadline:
        time.sleep(0.2)
    return not running_work(session)


class Watcher(threading.Thread):
    """keep() every EVERY seconds while the feed runs."""
    EVERY = 2.0

    def __init__(self, opener):
        super().__init__(daemon=True, name="blender-card")
        self.opener, self.stopped, self.said = opener, threading.Event(), None

    def run(self):
        while not self.stopped.wait(self.EVERY):
            try:
                keep(self.opener)
                self.said = None
            except Exception as error:  # noqa: BLE001 - said once, tried again
                if str(error) != self.said:
                    self.said = str(error)
                    print(json.dumps({"blender_card": "failed", "error": str(error)[:200]}, ensure_ascii=False), file=sys.stderr, flush=True)

    def stop(self):
        self.stopped.set()
