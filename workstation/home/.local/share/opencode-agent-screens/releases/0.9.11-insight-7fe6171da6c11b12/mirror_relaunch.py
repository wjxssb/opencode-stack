#!/usr/bin/env python3
"""Mirror hosts that run now, brought onto a release, nothing of them lost (2026-11-29). A go-live restarts only the
agent-screens service; each mirror card (mirror_host.py: a program of the user's desktop shown in OpenCode's side panel)
is a process of its own, in a scope of its own, and kept running the code it was started with: the user's WeChat card ran
0.9.3 hours after 0.9.4 went live.

For each mirror host of the live cards folder that runs another release's mirror_host.py:
  1. It waits until nobody is at the card: no input in it for a while (DIR/input.json, the feed's DIR/person.json and
     user-hand.json, no button down on the agent screen). Not quiet within --wait: it is left as it is, and said so.
  2. It starts the release's mirror_host.py with the same words and --replaces PID:START:WINDOW, in a scope of its own as
     card_open.py starts one. That host shows its window exactly where the old one is, just below it, tagged
     _OPENCODE_REPLACES: the tiler and the feed (agent_screens.cards_of) do not count it while the old one is there, and in
     the look after the old one went it is the same card (same id, same folder, on the stage when the old one was).
  3. The new host asks the old one to go: SIGUSR1 when the old release can hand over (it leaves the program in front and
     writes DIR/handover.json with what it held), else SIGTERM (it lets go of what is held and puts back what was in front,
     as a card's closing does; quiet, it holds nothing). It waits for it to go.
  4. Done when host.json names the new host, the old one has gone and the new window carries the card's tag. If the new
     host ended before it took over, the old one is still the card (untouched). If both have gone (the new one failed after
     the old one went), the old release's host is started again on the same window and folder.

  mirror_relaunch.py --to RELEASE [--cards DIR] [--wait S] [--plan] [--unscoped]      prints one JSON object

--plan only reads: which hosts would be brought over, from which release, and whether they are quiet now.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stage  # noqa: E402

HANDOVER_MARK = "def hand_over(self)"   # a mirror_host.py that hands over what it holds on SIGUSR1 (0.9.7 and later)
QUIET = 10.0                # no input this long in a card whose host cannot hand over (it puts the old window back 0.9 s
                            # after an input; a select there is gone with that anyway)
QUIET_HANDOVER = 2.0        # ...and in one that can (what it holds goes over; only a drag or a held key would not)
WAIT = 120.0                # how long a busy card is waited for
TAKEN = float(os.environ.get("OPENCODE_MIRROR_RELAUNCH_TAKEN") or 0) or 25.0   # how long a takeover is waited for; after it, "pending"
MEMORY = "8G"               # the scope of a card's host (card_open.MEMORY)
SERVICE_ONLY = {"INVOCATION_ID", "JOURNAL_STREAM", "SYSTEMD_EXEC_PID", "MEMORY_PRESSURE_WATCH", "MEMORY_PRESSURE_WRITE",
                "NOTIFY_SOCKET", "WATCHDOG_PID", "WATCHDOG_USEC", "LISTEN_FDS", "LISTEN_PID", "LISTEN_FDNAMES"}


def read_json(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def start_of(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def alive(pid, start):
    """Whether that process runs (one that ended and whose parent has not read its end yet does not)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return start is not None and int(fields[19]) == start and fields[0] not in ("Z", "X")
    except (OSError, ValueError, IndexError, TypeError):
        return False


def default_cards():
    return Path(stage.state_path()).with_name("cards")


def word(words, name):
    return words[words.index(name) + 1] if name in words[:-1] else None


def hosts(cards):
    """The mirror hosts of cards in CARDS that run now: one dict each, with whether host.json names it (a host that is
    not its card's is a stray, left alone)."""
    root = str(Path(cards).resolve()) + "/"
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            words = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")[:-1]
        except OSError:
            continue
        at = next((i for i, w in enumerate(words) if w.endswith("/mirror_host.py")), None)
        if at is None or words[0].endswith("systemd-run"):
            continue
        folder = word(words[at + 1:], "--dir")
        if not folder or not (str(Path(folder).resolve()) + "/").startswith(root):
            continue
        start = start_of(pid)
        record = read_json(Path(folder) / "host.json")
        script = Path(words[at]).resolve()
        found.append({"pid": pid, "start": start, "dir": str(Path(folder)), "card": Path(folder).name,
                      "script": str(script), "release": str(script.parent), "argv": words,
                      "window": (record.get("windows") or [None])[0],
                      "theirs": record.get("pid") == pid and record.get("start") == start,
                      "handover": HANDOVER_MARK in (script.read_text(errors="replace") if script.exists() else "")})
    return sorted(found, key=lambda h: h["card"])


def busy(host, now=None, look=True):
    """Why the card's user may be at it now, or None. look=False: the files only, no question to the agent screen."""
    now = time.time() if now is None else now
    quiet = QUIET_HANDOVER if host["handover"] else QUIET
    for name in ("input.json", "person.json"):
        ts = read_json(Path(host["dir"]) / name).get("ts")
        if isinstance(ts, (int, float)) and now - ts < quiet:
            return f"input in the card {now - ts:.1f} s ago ({name})"
    hand = read_json(stage.user_path())
    ts = hand.get("ts")
    # A held button counts for stage.DOWN at most, as stage.at_it counts it: the feed lets go of what a client that went
    # away held without writing the file again (Codex on pull request 63).
    if hand.get("wid") == host["window"] and isinstance(ts, (int, float)) and \
            now - ts < (max(quiet, stage.DOWN) if hand.get("down") else quiet):
        return "the user acts in it through the panel"
    if look:
        # A host before 0.9.7 writes no input.json: input through the Agent 屏幕 view itself leaves no record, so the agent
        # screen's own idle time stands in for it while the card is shown there (Codex on pull request 63).
        held = input_down(host["argv"], host["window"], None if host["handover"] else quiet)
        if held:
            return held
    return None


def input_down(words, window=None, quiet=None):
    """What is held down on the agent screen the card is on (read only): a pointer button, or a key (a Ctrl held over a
    pause would reach the desktop's program as nothing once the old host lets go of it; Codex on pull request 63).
    With QUIET: also input on that screen less than QUIET seconds ago (its X server's idle time, MIT-SCREEN-SAVER)
    while the card WINDOW is shown there (on the stage, or with the keyboard); without that extension, the card being
    shown is enough. None when nothing is."""
    display_name, auth = word(words, "--host-display"), word(words, "--host-xauthority") or ""
    if not display_name:
        return False
    saved = os.environ.get("XAUTHORITY")
    try:
        if auth:
            os.environ["XAUTHORITY"] = auth
        from Xlib import display
        d = display.Display(display_name)
        try:
            if d.screen().root.query_pointer().mask & 0x1F00:
                return "a button is down on the agent screen"
            if any(d.query_keymap()):
                return "a key is down on the agent screen"
            if quiet is not None and shown(d, window):
                try:
                    idle = d.screen().root.screensaver_query_info().idle / 1000.0
                except Exception:  # noqa: BLE001 - no MIT-SCREEN-SAVER: when the last input was is not known
                    return "the card is shown on the agent screen, which cannot tell when it last had input"
                if idle < quiet:
                    return f"input on the agent screen {idle:.1f} s ago while the card is shown there"
            return None
        finally:
            d.close()
    except Exception:  # noqa: BLE001 - the agent screen is not there: nobody can press on it
        return None
    finally:
        if auth:
            if saved is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = saved


def shown(d, window):
    """Whether the card window is where the user can work in it: on the stage (no stage written: always), or with the
    keyboard."""
    if not stage.state_path().exists() or stage.read_state()["selected"] == window:
        return True
    try:
        return getattr(d.get_input_focus().focus, "id", None) == window
    except Exception:  # noqa: BLE001
        return True


def environment(pid):
    try:
        pairs = Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "replace").split("\0")
    except OSError:
        return dict(os.environ)
    env = dict(p.split("=", 1) for p in pairs if "=" in p)
    return {k: v for k, v in env.items() if k not in SERVICE_ONLY}


def line_for(host, script, replaces, scoped):
    """The command of the host that takes over: the same interpreter, its flags and the same words, the other script."""
    words = host["argv"]
    at = next(i for i, w in enumerate(words) if w.endswith("/mirror_host.py"))
    rest, kept = words[at + 1:], []
    skip = False
    for w in rest:                   # (a host that took over itself has its own --replaces)
        if skip:
            skip = False
            continue
        if w == "--replaces":
            skip = True
            continue
        if w.startswith("--replaces=") or w == "--handover":
            continue
        kept.append(w)
    line = [*words[:at], str(script), *kept]
    if replaces:
        line += ["--replaces", f"{host['pid']}:{host['start']}:{host['window']}", *(["--handover"] if host["handover"] else [])]
    if scoped:
        line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{host['card']}-{int(time.time() * 1000)}",
                "-p", f"MemoryMax={MEMORY}", "-p", "TimeoutStopSec=10", "--", *line]
    return line


def start(host, script, replaces, scoped):
    with open(Path(host["dir"]) / "host.log", "ab") as log:
        return subprocess.Popen(line_for(host, script, replaces, scoped), env=environment(host["pid"]), stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True)


def tagged(host, wid):
    """Whether WID on the agent screen is a window of the card (its _OPENCODE_CARD tag)."""
    words = host["argv"]
    display_name, auth = word(words, "--host-display"), word(words, "--host-xauthority") or ""
    saved = os.environ.get("XAUTHORITY")
    try:
        if auth:
            os.environ["XAUTHORITY"] = auth
        from Xlib import X, display
        d = display.Display(display_name)
        try:
            value = d.create_resource_object("window", wid).get_full_property(d.intern_atom("_OPENCODE_CARD"), X.AnyPropertyType)
            raw = value.value if value else b""
            return (raw.encode() if isinstance(raw, str) else bytes(raw)).decode("utf-8", "replace") == host["card"]
        finally:
            d.close()
    except Exception:  # noqa: BLE001
        return False
    finally:
        if auth:
            if saved is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = saved


def wait_for(check, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    return check()


def bring_over(host, release, scoped):
    """One host onto RELEASE: a result dict ("ok": True when the card runs RELEASE's host now)."""
    script = Path(release) / "mirror_host.py"
    result = {"card": host["card"], "from": host["release"], "to": str(release), "handover": host["handover"],
              "old": {"pid": host["pid"], "window": host["window"]}}
    proc = start(host, script, True, scoped)
    pid = proc.pid                  # (systemd-run --scope runs the command as itself)

    def taken():
        record = read_json(Path(host["dir"]) / "host.json")
        return record.get("pid") == pid and not alive(host["pid"], host["start"]) and record.get("windows")

    wait_for(lambda: taken() or proc.poll() is not None, TAKEN)
    record = read_json(Path(host["dir"]) / "host.json")
    old_alive = alive(host["pid"], host["start"])
    if taken() and proc.poll() is None:
        wid = (record.get("windows") or [None])[0]
        result.update(ok=tagged(host, wid), new={"pid": pid, "window": wid})
        if not result["ok"]:
            result["why"] = "the new window does not carry the card's tag"
        return result
    if proc.poll() is None:
        # The new host still runs: it waits for the old one (a stopped process takes the signal when it runs again), or
        # the old one has gone and it is about to say it is the card. Either way it is the one that takes over: never
        # ended, and nothing else is started beside it (Codex on pull request 63).
        result.update(ok=False, pending=True, new={"pid": pid},
                      why="the old host has not gone yet; the new one waits for it and takes over when it goes" if old_alive
                      else "the old host has gone and the new one has not said yet that it is the card; it still runs")
        return result
    if old_alive:
        # The new host ended before it asked the old one to go (it did not start): the old one is the card still
        result.update(ok=False, why="the new host did not start; the card keeps its host", kept=True,
                      log=tail(Path(host["dir"]) / "host.log"))
        return result
    # Both gone: the card would be lost. Its own release's host again, on the same window and folder.
    end = read_json(Path(host["dir"]) / "app-exit.json")
    if end.get("why") in ("closed", "gone"):
        result.update(ok=True, why=f"the card ended meanwhile ({end['why']})", ended=end["why"])
        return result
    back = start(host, Path(host["script"]), False, scoped)
    came = wait_for(lambda: read_json(Path(host["dir"]) / "host.json").get("pid") == back.pid, TAKEN)
    result.update(ok=False, why="the new host ended after the old one went; the old release's host was started again",
                  restarted={"pid": back.pid, "came": bool(came)}, log=tail(Path(host["dir"]) / "host.log"))
    return result


def tail(path, size=1500):
    try:
        return Path(path).read_bytes()[-size:].decode("utf-8", "replace")
    except OSError:
        return ""


def relaunch(release, cards=None, wait=WAIT, plan=False, scoped=None):
    """Every mirror host of CARDS that runs another release, onto RELEASE: {"brought", "left", "strays", "already"}."""
    release = Path(release).resolve()
    assert (release / "mirror_host.py").exists() and HANDOVER_MARK in (release / "mirror_host.py").read_text(), \
        ("NOT_A_RELEASE_THAT_TAKES_OVER", str(release))
    cards = Path(cards) if cards else default_cards()
    if scoped is None:
        scoped = bool(shutil.which("systemd-run")) and subprocess.run(
            ["systemctl", "--user", "is-system-running"], capture_output=True, text=True).stdout.strip() in ("running", "degraded")
    out = {"to": str(release), "brought": [], "left": [], "strays": [], "already": []}
    todo, found = [], hosts(cards) if cards.is_dir() else []
    # A host started to take over that still waits for the old one to go (pending): the card has its new host already,
    # never a second one (two would both take over once the old one went; Codex on pull request 63).
    waiting = {h["card"]: h for h in found if not h["theirs"] and "--replaces" in h["argv"]}
    for host in found:
        if not host["theirs"]:
            if host["card"] in waiting and waiting[host["card"]] is host:
                continue
            out["strays"].append({"card": host["card"], "pid": host["pid"], "release": host["release"]})
        elif host["card"] in waiting:
            out["brought"].append({"card": host["card"], "from": host["release"], "to": waiting[host["card"]]["release"],
                                   "ok": False, "pending": True, "new": {"pid": waiting[host["card"]]["pid"]},
                                   "why": "a new host already waits for this one to go; no second one is started"})
        elif Path(host["release"]) == release:
            out["already"].append(host["card"])
        else:
            todo.append(host)
    if plan:
        out["would"] = [{"card": h["card"], "from": h["release"], "handover": h["handover"], "busy": busy(h, look=False)} for h in todo]
        return out
    for host in todo:
        deadline = time.monotonic() + wait
        why = busy(host)
        while why and time.monotonic() < deadline:
            time.sleep(0.5)
            why = busy(host)
        if why:
            out["left"].append({"card": host["card"], "release": host["release"], "why": why})
            continue
        if not alive(host["pid"], host["start"]):
            continue                # it ended meanwhile (the card was closed)
        out["brought"].append(bring_over(host, release, scoped))
    out["ok"] = all(r["ok"] for r in out["brought"]) and not out["left"]
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--to", required=True, help="the release folder whose mirror_host.py the hosts run from then on")
    p.add_argument("--cards", help="the cards folder (default: the live one beside the agent screen's settings)")
    p.add_argument("--wait", type=float, default=WAIT, help="how long a card the user is at is waited for")
    p.add_argument("--plan", action="store_true", help="only read")
    p.add_argument("--unscoped", action="store_true", help="no systemd scope for the new hosts (tests)")
    a = p.parse_args()
    out = relaunch(a.to, a.cards, a.wait, a.plan, False if a.unscoped else None)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    sys.exit(0 if a.plan or out["ok"] else 1)


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    main()
