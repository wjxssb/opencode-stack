#!/usr/bin/env python3
"""One GUI session = one systemd unit running this host: a nested Xephyr screen on the agent screen (:418), openbox
inside it (every app window maximized, undecorated, so nothing is cut off or stacked), the application, and a small
control bar on :418 with which a person takes over or hands back at any time.

Control state lives in <session>/control.json: {"mode": "agent"|"human"|"paused", "by": ..., "ts": ...}. The capability
reads it before every GUI-affecting write. The bar and the Xephyr window title show who is in control.

Usage: gui_host.py --session DIR --display N --width W --height H --scale S --title T [--app-env JSON] -- app argv...
The app gets DISPLAY=:N, the scale environment and --app-env (what its capability gave it). When the app exits, the host exits and the unit ends.

OUTSIDE THE SANDBOX (review 43b, finding 5). This host runs with the person's rights. Every fixed helper it starts (Xephyr, openbox, xdpyinfo,
wmctrl, the python of the control bar) goes through the one host-helper authority, capkit/boundary.py: by its absolute path (boundary.HOST) and in
host_env (nothing inherited: no search path, loader or python setting of anybody's), told only its screen, scale and language. The application is
the one program started otherwise: by its own absolute path (never found on a search path), in its own environment.
"""
import argparse
import json
import os
import re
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
from capkit.boundary import HOST, host_popen, host_run  # noqa: E402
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
            r = host_run([HOST["xdpyinfo"], "-display", display], capture_output=True)
            if r.returncode == 0:
                return True
        time.sleep(0.2)
    return False


def fit_windows(more: dict, width: int, height: int, state: dict) -> None:
    """Keep every window readable and inside the screen: the app's main (first, largest) window maximized, any other
    window larger than the screen shrunk to fit and any window hanging off an edge moved back in."""
    out = host_run([HOST["wmctrl"], "-l", "-G"], more=more, capture_output=True, text=True).stdout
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
                host_run([HOST["wmctrl"], "-i", "-r", wid, "-b", "add,maximized_vert,maximized_horz"], more=more)
                state["maximized"] = True
            elif w > width or h > height:
                # The screen became smaller after the window manager began: it goes on with the old size (openbox 3.6), so the window is cut off.
                host_run([HOST["wmctrl"], "-i", "-r", wid, "-b", "remove,maximized_vert,maximized_horz"], more=more)
                host_run([HOST["wmctrl"], "-i", "-r", wid, "-e", f"0,0,0,{width},{height}"], more=more)
            continue
        nw, nh = min(w, width - 20), min(h, height - 20)
        nx, ny = min(max(0, x), width - nw), min(max(0, y), height - nh)
        if (nw, nh, nx, ny) != (w, h, x, y):
            host_run([HOST["wmctrl"], "-i", "-r", wid, "-e", f"0,{nx},{ny},{nw},{nh}"], more=more)


FONTS = ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


def opening(display: str, name: str) -> None:
    """What the screen shows until the application's window is there: a program takes its time, and a black window looks broken."""
    from PIL import Image, ImageDraw, ImageFont
    from Xlib import display as xdisplay
    d = xdisplay.Display(display)
    try:
        root = d.screen().root
        size = root.get_geometry()
        picture = Image.new("RGB", (size.width, size.height), (24, 24, 24))
        font = next((ImageFont.truetype(f, max(16, size.height // 32)) for f in FONTS if os.path.exists(f)), None)
        if font:
            ImageDraw.Draw(picture).text((size.width // 2, size.height // 2), f"正在打开 {name}…", fill=(150, 150, 150), font=font, anchor="mm")
        ground = root.create_pixmap(size.width, size.height, d.screen().root_depth)
        ground.put_pil_image(ground.create_gc(), 0, 0, picture)
        root.change_attributes(background_pixmap=ground)
        root.clear_area()
        d.sync()
    finally:
        d.close()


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


def last_words(log: Path) -> str:
    lines = [x for x in log.read_text(errors="replace").splitlines() if x.strip()] if log.exists() else []
    return lines[-1][:300] if lines else "it said nothing"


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
    ap.add_argument("--app-env", default="{}", help="the application's environment (JSON object), its alone")
    ap.add_argument("app", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    app = a.app[1:] if a.app and a.app[0] == "--" else a.app
    sdir = Path(a.session)
    sdir.mkdir(parents=True, exist_ok=True)
    disp = f":{a.display}"
    app_env = json.loads(a.app_env)
    if app and not os.path.isabs(app[0]) or not isinstance(app_env, dict):
        print(f"gui_host: not started: the application is started by its absolute path, not {app[:1]}, with an environment object", file=sys.stderr)
        return 2
    app_env = {str(k): str(v) for k, v in app_env.items()}
    # what every helper is told (boundary.HOST_MORE): its language as this host has it, no GPU, and below, its screen
    told = {k: v for k, v in os.environ.items() if re.fullmatch(r"LANG|LANGUAGE|LC_[A-Z]+", k)}
    told.update({k: v for k, v in app_env.items() if k in ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "__NV_PRIME_RENDER_OFFLOAD",
                                                            "__GLX_VENDOR_LIBRARY_NAME", "LIBGL_ALWAYS_SOFTWARE", "GALLIUM_DRIVER")})
    on_host = {**told, "DISPLAY": a.host_display, "XAUTHORITY": a.host_xauthority}
    inside = {**told, "DISPLAY": disp}
    children = []

    def spawn(argv, more, name):
        """A fixed helper: one of boundary.HOST, in host_env and `more`."""
        log = open(sdir / f"{name}.log", "ab")
        p = host_popen(argv, more=more, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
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
    xephyr = spawn([HOST["Xephyr"], disp, "-screen", f"{a.width}x{a.height}", "-resizeable", "-title", title,
                    "-nolisten", "tcp", "-noreset", "-dpi", str(int(96 * a.scale))], on_host, "xephyr")
    if not wait_x(disp):
        code = xephyr.poll()
        why = (f"its window server (Xephyr on {a.host_display}) was ended by {signal.Signals(-code).name}, so something else on this computer ended it"
               if code is not None and code < 0 else f"its window server (Xephyr on {a.host_display}) stopped with exit code {code}: {last_words(sdir / 'xephyr.log')}"
               if code is not None else f"its window server (Xephyr on {a.host_display}) did not answer in 20 s")
        atomic_write_json(sdir / "not-started.json", {"why": why, "ts": time.time()})
        print(why, file=sys.stderr)
        shutdown()
    try:
        opening(disp, a.title.split(" · ")[0])
    except Exception as e:  # noqa: BLE001 - only how the wait looks
        print(f"opening: {e}", file=sys.stderr)
    # the application's: this host's environment as the unit has it, then what its capability gave it, then its screen
    nested = {k: v for k, v in {**os.environ, **app_env}.items() if k not in ("XAUTHORITY", "WAYLAND_DISPLAY")}
    nested["DISPLAY"] = disp
    rc = sdir / "openbox-rc.xml"
    rc.write_text(OPENBOX_RC)
    spawn([HOST["openbox"], "--sm-disable", "--config-file", str(rc)], inside, "openbox")
    time.sleep(0.4)
    if not a.no_bar:
        if SHARED_BAR.is_file() and os.access(SHARED_BAR, os.X_OK):
            # It sizes itself from the screen's interface scale: no GDK scale of ours on top of it.
            spawn([HOST["python3"], "-I", "-B", str(SHARED_BAR), "--session", str(sdir), "--title", a.title], on_host, "bar")
        else:
            bar_scale = 2 if host_run([HOST["xdpyinfo"], "-display", a.host_display], more=on_host, capture_output=True,
                                      text=True).stdout.find("3840x2160") >= 0 else 1
            spawn([HOST["python3"], "-I", "-B", str(HERE / "control_bar.py"), "--session", str(sdir), "--title", a.title],
                  {**on_host, "GDK_SCALE": str(bar_scale)}, "bar")
    atomic_write_json(sdir / "gui.json", {"display": disp, "host_display": a.host_display, "width": a.width,
                                          "height": a.height, "scale": a.scale, "title": a.title,
                                          "host_pid": os.getpid(), "xephyr_pid": xephyr.pid, "ts": time.time()})
    proc = None
    if app:  # the approved application: by its own absolute path (above), in its own environment
        log = open(sdir / "app.log", "ab")
        proc = subprocess.Popen(app, env={**nested, **scale_env(a.scale)}, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        children.append(("app", proc))
    fit_state: dict = {}
    while True:
        time.sleep(0.5)
        try:
            geo = read_json(sdir / "gui.json", {}) or {}
            fit_windows(inside, geo.get("width", a.width), geo.get("height", a.height), fit_state)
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
