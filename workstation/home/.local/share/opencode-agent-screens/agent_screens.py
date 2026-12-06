#!/usr/bin/env python3
"""Agent windows as small windows on the user's desktop (2026-11-07).

The agents' browsers run on a private X screen so they never take the user's mouse or keyboard. That made them
invisible, cut off and stacked on each other. This service shows each agent browser window as a small window of its
own on the desktop, mirrored from the private screen and sized to it:

- a new agent window gets its mirror at once; the user's keyboard focus goes straight back to where it was;
- the user can work in a mirror (a sign-in, a click): it is a window like any other;
- closing a mirror closes the agent window behind it, which frees it (the last window of a browser ends that browser);
- when the agent closes its window, the mirror goes away;
- agent windows are kept apart on the private screen, so no mirror shows another window's pixels.

Each mirror is x11vnc for one window (-id), on loopback, with a random password kept in the user's private runtime
directory, and TigerVNC's viewer on the desktop. Nothing listens beyond 127.0.0.1.
"""
import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

POLL = 0.7
MIN_SIZE = (200, 150)          # smaller managed windows (a dialog of a page) are not mirrored on their own
GAP = 8                        # pixels between windows on the private screen


def run(args, env, timeout=5):
    try:
        return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def alive(proc):
    return proc is not None and proc.poll() is None


class Screens:
    def __init__(self, private, private_auth, desktop_env, run_dir, viewer, log):
        self.private = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": private,
                        **({"XAUTHORITY": private_auth} if private_auth else {})}
        self.desktop = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **desktop_env}
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.run_dir, 0o700)
        self.viewer = viewer
        self.log = log
        self.mirrors = {}   # agent window id -> {"server", "viewer", "dir", "title", "geometry"}
        self.closing = set()
        self.screen = self.screen_size()

    # ---- the private screen -------------------------------------------------------------------------------------
    def screen_size(self):
        out = run(["xdpyinfo"], self.private)
        for line in (out.stdout if out else "").splitlines():
            if "dimensions:" in line:
                w, h = line.split()[1].split("x")
                return int(w), int(h)
        return 1280, 900

    def windows(self):
        """Managed windows on the private screen, all of them the agents' (it shows nothing else): id -> (pid, x, y, w,
        h, class, title). Not filtered by WM_CLASS: Chrome takes its class from whoever launched it."""
        # wmctrl -lpG: id desktop pid x y w h host title (the class column of -x may hold spaces, so it is not read)
        out = run(["wmctrl", "-lpG"], self.private)
        found = {}
        for line in (out.stdout if out and out.returncode == 0 else "").splitlines():
            parts = line.split(None, 8)
            if len(parts) < 7:
                continue
            wid, _desk, pid, x, y, w, h = parts[:7]
            title = parts[8] if len(parts) > 8 else ""
            if int(w) < MIN_SIZE[0] or int(h) < MIN_SIZE[1]:
                continue
            found[int(wid, 16)] = (int(pid), int(x), int(y), int(w), int(h), "", title)
        return found

    def place(self, windows):
        """Keep windows apart: shelf-pack them on the private screen in the order they appeared."""
        width, height = self.screen = self.screen_size()
        x = y = shelf = 0
        for wid in sorted(windows):
            _pid, wx, wy, w, h, _cls, _title = windows[wid]
            if x and x + w > width:
                x, y, shelf = 0, y + shelf + GAP, 0
            if y + h > height:      # no room left: the rest may overlap (their mirrors can then show a neighbour)
                break
            if (wx, wy) != (x, y):
                run(["wmctrl", "-ir", hex(wid), "-e", f"0,{x},{y},-1,-1"], self.private)
            x, shelf = x + w + GAP, max(shelf, h)

    # ---- mirrors on the desktop ---------------------------------------------------------------------------------
    def focused(self):
        out = run(["xdotool", "getactivewindow"], self.desktop)
        return out.stdout.strip() if out and out.returncode == 0 else None

    def open_mirror(self, wid, title, geometry):
        folder = self.run_dir / f"w{wid:x}"
        folder.mkdir(exist_ok=True)
        os.chmod(folder, 0o700)
        secret = folder / "passwd"
        made = run(["x11vnc", "-storepasswd", secrets.token_hex(4), str(secret)], self.private, timeout=10)
        if not made or made.returncode != 0:
            return None
        port = free_port()
        name = f"Agent · {title}"[:120]
        server = subprocess.Popen(
            ["x11vnc", "-id", hex(wid), "-localhost", "-rfbport", str(port), "-rfbauth", str(secret), "-shared",
             "-forever", "-noxdamage", "-xkb", "-skip_lockkeys", "-quiet", "-desktop", name],
            env=self.private, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if server.poll() is not None:
                    return None
                time.sleep(0.1)
        before = self.focused()
        viewer = subprocess.Popen(
            [self.viewer, f"-PasswordFile={secret}", "-RemoteResize=0", "-Shared", f"127.0.0.1::{port}"],
            env=self.desktop, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        mirror = {"server": server, "viewer": viewer, "dir": folder, "title": title, "geometry": geometry, "port": port}
        self.give_focus_back(viewer, before)
        self.event("mirror_opened", wid=wid, title=title, size=list(geometry[2:]))
        return mirror

    def give_focus_back(self, viewer, before):
        """The mirror appears without taking the keyboard: once its window maps, the window that had focus gets it
        back (the desktop may focus a new window on its own)."""
        if not before:
            return
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and alive(viewer):
            out = run(["xdotool", "search", "--onlyvisible", "--pid", str(viewer.pid)], self.desktop)
            if out and out.stdout.split():
                time.sleep(0.15)
                if self.focused() != before:
                    run(["xdotool", "windowactivate", before], self.desktop)
                return
            time.sleep(0.05)

    def stop_mirror(self, wid):
        mirror = self.mirrors.pop(wid, None)
        if not mirror:
            return
        for proc in (mirror["viewer"], mirror["server"]):
            if alive(proc):
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
        for proc in (mirror["viewer"], mirror["server"]):
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        shutil.rmtree(mirror["dir"], ignore_errors=True)

    def event(self, name, **fields):
        line = json.dumps({"event": name, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **fields}, ensure_ascii=False)
        print(line, flush=True)
        try:
            with open(self.log, "a") as out:
                out.write(line + "\n")
        except OSError:
            pass

    # ---- one pass -----------------------------------------------------------------------------------------------
    def step(self):
        windows = self.windows()
        self.place(windows)
        windows = self.windows()
        # The agent closed a window: its mirror goes.
        for wid in [w for w in self.mirrors if w not in windows]:
            self.stop_mirror(wid)
            self.closing.discard(wid)
            self.event("mirror_closed", wid=wid, by="agent")
        for wid, (pid, x, y, w, h, wmclass, title) in windows.items():
            mirror = self.mirrors.get(wid)
            if mirror and not alive(mirror["viewer"]) and alive(mirror["server"]):
                # The user closed the mirror: close the agent window behind it, which frees it.
                self.stop_mirror(wid)
                self.closing.add(wid)
                run(["wmctrl", "-ic", hex(wid)], self.private)
                self.event("agent_window_closed_by_user", wid=wid, pid=pid, wm_class=wmclass, title=title)
                continue
            if mirror and not alive(mirror["server"]):
                self.stop_mirror(wid)   # the stream ended on its own (a resize the server could not follow): reopen
                mirror = None
            if wid in self.closing:
                continue
            if not mirror:
                opened = self.open_mirror(wid, title, (x, y, w, h))
                if opened:
                    self.mirrors[wid] = opened

    def close_all(self):
        for wid in list(self.mirrors):
            self.stop_mirror(wid)


def desktop_from_manager():
    """The desktop session's DISPLAY/XAUTHORITY as the systemd user manager holds them (GNOME imports them)."""
    env = {}
    # The user manager is reached through XDG_RUNTIME_DIR (and the session bus when set); without them the query
    # fails and no desktop is ever found (2026-11-07: the first live start waited forever).
    probe = {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        probe["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    out = run(["systemctl", "--user", "show-environment"], probe)
    for line in (out.stdout if out else "").splitlines():
        key, _, value = line.partition("=")
        if key in ("DISPLAY", "XAUTHORITY") and value and not value.startswith("$'"):
            env[key] = value
    return env


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--private", default=os.environ.get("OPENCODE_AGENT_DISPLAY", ":418"))
    parser.add_argument("--private-auth", default=os.environ.get(
        "OPENCODE_AGENT_XAUTHORITY", str(Path.home() / ".local/state/opencode-browser-private-display/Xauthority")))
    parser.add_argument("--desktop", default=os.environ.get("OPENCODE_DESKTOP_DISPLAY"))
    parser.add_argument("--desktop-auth", default=os.environ.get("OPENCODE_DESKTOP_XAUTHORITY"))
    parser.add_argument("--run-dir", default=str(Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                                                 / "opencode-agent-screens"))
    parser.add_argument("--log", default=str(Path.home() / ".local/state/opencode-agent-screens/events.jsonl"))
    parser.add_argument("--viewer", default=shutil.which("vncviewer") or str(Path.home() / ".local/bin/vncviewer"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    Path(args.log).parent.mkdir(parents=True, exist_ok=True)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    screens = None
    waiting = False
    try:
        while not stop:
            desktop = ({"DISPLAY": args.desktop, **({"XAUTHORITY": args.desktop_auth} if args.desktop_auth else {})}
                       if args.desktop else desktop_from_manager())
            if not desktop.get("DISPLAY"):
                if not waiting:
                    print(json.dumps({"event": "waiting_for_desktop"}), flush=True)
                    waiting = True
                time.sleep(5)       # no desktop session yet (a login screen): nothing to show on
                continue
            if waiting:
                print(json.dumps({"event": "desktop_found", "display": desktop["DISPLAY"]}), flush=True)
                waiting = False
            if screens is None or screens.desktop.get("DISPLAY") != desktop["DISPLAY"]:
                if screens:
                    screens.close_all()
                screens = Screens(args.private, args.private_auth, desktop, args.run_dir, args.viewer, args.log)
            screens.step()
            if args.once:
                break
            time.sleep(POLL)
    finally:
        if screens:
            screens.close_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
