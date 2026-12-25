#!/usr/bin/env python3
"""One GUI session = one systemd unit running this host: a nested Xephyr screen on the agent screen (:418), openbox
inside it (every app window maximized, undecorated, so nothing is cut off or stacked), the application, and a small
control bar on :418 with which a person takes over or hands back at any time.

Control state lives in <session>/control.json: {"mode": "agent"|"human"|"paused", "by": ..., "ts": ...}. The capability
reads it before every GUI-affecting write. The bar and the Xephyr window title show who is in control.

Usage: gui_host.py --session DIR --display N --width W --height H --scale S --title T -- app argv...
The app inherits DISPLAY=:N and the scale environment. When the app exits, the host exits and the unit ends.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The agent screen's control bar, the one every agent window has (agent-screens control_bar.py, same --session/--title
# protocol as capkit's own): Blender's window and the web pages then show and work alike (2026-11-14, the user:
# 「blender上栏的显示和网页的显示操作不一样，修复统一化。要好看ui审美」). capkit's own bar stays for a host without it.
SHARED_BAR = Path(os.environ.get("OPENCODE_AGENT_CONTROL_BAR", str(Path.home() / ".local/bin/opencode-agent-control-bar")))
sys.path.insert(0, str(HERE.parent))
from capkit.store import atomic_write_json, read_json  # noqa: E402

OPENBOX_RC = """<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc">
  <focus><focusNew>yes</focusNew><followMouse>no</followMouse></focus>
  <placement><policy>Smart</policy></placement>
  <desktops><number>1</number></desktops>
  <applications>
    <application class="*" type="normal"><decor>no</decor><maximized>yes</maximized></application>
  </applications>
</openbox_config>
"""


def wait_x(display: str, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(f"/tmp/.X11-unix/X{display.lstrip(':')}").exists():
            r = subprocess.run(["xdpyinfo", "-display", display], capture_output=True)
            if r.returncode == 0:
                return True
        time.sleep(0.2)
    return False


def fit_windows(env: dict, width: int, height: int, state: dict) -> None:
    """Keep every window readable and inside the screen: the app's main (first, largest) window maximized, any other
    window larger than the screen shrunk to fit and any window hanging off an edge moved back in."""
    out = subprocess.run(["wmctrl", "-l", "-G"], env=env, capture_output=True, text=True).stdout
    wins = []
    for line in out.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        wid, _desk, x, y, w, h = parts[0], parts[1], *map(int, parts[2:6])
        wins.append((wid, x, y, w, h))
    if not wins:
        return
    main = state.get("main")
    if main not in [w[0] for w in wins]:
        main = max(wins, key=lambda w: w[3] * w[4])[0]
        state["main"] = main
        state["maximized"] = False
    for wid, x, y, w, h in wins:
        if wid == main:
            if not state.get("maximized") or w < width * 0.9 or h < height * 0.9:
                subprocess.run(["wmctrl", "-i", "-r", wid, "-b", "add,maximized_vert,maximized_horz"], env=env)
                state["maximized"] = True
            continue
        nw, nh = min(w, width - 20), min(h, height - 20)
        nx, ny = min(max(0, x), width - nw), min(max(0, y), height - nh)
        if (nw, nh, nx, ny) != (w, h, x, y):
            subprocess.run(["wmctrl", "-i", "-r", wid, "-e", f"0,{nx},{ny},{nw},{nh}"], env=env)


def scale_env(scale: float) -> dict:
    whole = max(1, int(scale))
    return {
        "GDK_SCALE": str(whole),
        "GDK_DPI_SCALE": f"{scale / whole:.3f}",
        "QT_AUTO_SCREEN_SCALE_FACTOR": "0",
        "QT_SCALE_FACTOR": f"{scale:.3f}",
        "QT_ENABLE_HIGHDPI_SCALING": "1",
        "XCURSOR_SIZE": str(int(24 * scale)),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--display", required=True, type=int)
    ap.add_argument("--host-display", default=":418")
    ap.add_argument("--host-xauthority", default=os.path.expanduser("~/.local/state/opencode-browser-private-display/Xauthority"))
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--title", default="OpenCode")
    ap.add_argument("--no-bar", action="store_true")
    ap.add_argument("app", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    app = a.app[1:] if a.app and a.app[0] == "--" else a.app
    sdir = Path(a.session)
    sdir.mkdir(parents=True, exist_ok=True)
    disp = f":{a.display}"
    host_env = {**os.environ, "DISPLAY": a.host_display, "XAUTHORITY": a.host_xauthority}
    children = []

    def spawn(argv, env, name):
        log = open(sdir / f"{name}.log", "ab")
        p = subprocess.Popen(argv, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        children.append((name, p))
        return p

    def shutdown(*_):
        for name, p in reversed(children):
            if p.poll() is None:
                p.terminate()
        for name, p in reversed(children):
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    if read_json(sdir / "control.json") is None:
        atomic_write_json(sdir / "control.json", {"mode": "agent", "by": "start", "ts": time.time()})
    title = f"{a.title} [{a.width}x{a.height} @{a.scale:g}x]"
    xephyr = spawn(["Xephyr", disp, "-screen", f"{a.width}x{a.height}", "-resizeable", "-title", title,
                    "-nolisten", "tcp", "-noreset", "-dpi", str(int(96 * a.scale))], host_env, "xephyr")
    if not wait_x(disp):
        print("Xephyr did not come up", file=sys.stderr)
        shutdown()
    nested = {k: v for k, v in os.environ.items() if k not in ("XAUTHORITY", "WAYLAND_DISPLAY")}
    nested["DISPLAY"] = disp
    rc = sdir / "openbox-rc.xml"
    rc.write_text(OPENBOX_RC)
    spawn(["openbox", "--sm-disable", "--config-file", str(rc)], nested, "openbox")
    time.sleep(0.4)
    if not a.no_bar:
        if SHARED_BAR.is_file() and os.access(SHARED_BAR, os.X_OK):
            # It sizes itself from the screen's interface scale: no GDK scale of ours on top of it.
            bar_env = {k: v for k, v in host_env.items() if k not in ("GDK_SCALE", "GDK_DPI_SCALE")}
            spawn(["/usr/bin/python3", "-I", "-B", str(SHARED_BAR), "--session", str(sdir), "--title", a.title],
                  bar_env, "bar")
        else:
            bar_scale = 2 if subprocess.run(["xdpyinfo", "-display", a.host_display], capture_output=True, text=True,
                                             env=host_env).stdout.find("3840x2160") >= 0 else 1
            spawn([sys.executable, "-B", str(HERE / "control_bar.py"), "--session", str(sdir), "--title", a.title],
                  {**host_env, "GDK_SCALE": str(bar_scale)}, "bar")
    atomic_write_json(sdir / "gui.json", {"display": disp, "host_display": a.host_display, "width": a.width,
                                          "height": a.height, "scale": a.scale, "title": a.title,
                                          "host_pid": os.getpid(), "xephyr_pid": xephyr.pid, "ts": time.time()})
    proc = spawn(app, {**nested, **scale_env(a.scale)}, "app") if app else None
    fit_state: dict = {}
    while True:
        time.sleep(0.5)
        try:
            geo = read_json(sdir / "gui.json", {}) or {}
            fit_windows(nested, geo.get("width", a.width), geo.get("height", a.height), fit_state)
        except Exception as e:  # noqa: BLE001 - fitting is best effort, never fatal
            print(f"fit: {e}", file=sys.stderr)
        if xephyr.poll() is not None:
            break
        if proc is not None and proc.poll() is not None:
            atomic_write_json(sdir / "app-exit.json", {"code": proc.returncode, "ts": time.time()})
            break
    shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
