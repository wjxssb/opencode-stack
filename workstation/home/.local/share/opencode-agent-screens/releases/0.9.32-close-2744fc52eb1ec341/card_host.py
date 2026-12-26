#!/usr/bin/env python3
"""One program the user opened in OpenCode's side panel, on a screen of its own (as capability-kernel's gui_host and the
visual sandbox do it): Xephyr as a window of the agent screen, as large as the panel shows it and resized with it; a
window manager inside that keeps the program's window filling it; a message bus of its own, so that nothing of the
user's running session is reached (a copy that runs there, a keyring, a portal) and the program's accessibility can be
asked about without touching anyone else's.

The program runs with the user's own settings and data (it is theirs), without what connects it to their live session
(SESSION_VARIABLES) and without credentials of this service. Its sound goes to the agents' silent sound graph unless
the panel asked for the user's own (--sound user).

  card_host.py --dir DIR --title T --host-display :418 --host-xauthority FILE --width W --height H --scale S
               --sound private|user|none --cwd DIR -- program arguments...

DIR/host.json {"pid", "start", "display", "bus", "windows"} is written for card_open.py; DIR/app-exit.json when the
program ended; DIR/<name>.log has the last of what the program (app) and what was started for it said. The host ends with
its program or its screen, and stops whatever it started. The screen lets in programs of this user only.
"""
import argparse
import collections
import ctypes
import json
import os
import pwd
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

DISPLAYS = range(540, 600)          # capability-kernel takes 460..519, the visual sandbox 340..399, tests 600 and up
LINGER = 3.0                        # a program that started another and ended: its screen waits this long for a window
CLOSING = 120.0                     # a tab that was closed this long ago: its program may have asked about unsaved work since
BACKDROP = "#141821"                # behind a window that does not fill the screen (agent_screens.BACKDROP)
LOG = 256 << 10                     # bytes that are kept of what a program says
LOG_EVERY = 0.5                     # how often they are written down while it goes on
LOG_PACE = 16 << 20                 # bytes a second taken from one that says a lot: it waits meanwhile
LOOK, IDLE = 0.1, 1.0               # how often the host looks while something comes or goes, and while a program just runs
SERVICES = ("ca.desrt.dconf", "org.a11y.Bus", "org.gtk.vfs.Daemon", "org.gtk.vfs.Metadata", "org.gtk.GLib.PACRunner")
# What connects a program to the user's live session (visual-sandbox's list): never given to it
SESSION_VARIABLES = ("DBUS_SESSION_BUS_ADDRESS", "SESSION_MANAGER", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO",
                     "GNOME_KEYRING_CONTROL", "XAUTHORITY", "AT_SPI_BUS_ADDRESS", "PULSE_SERVER", "PIPEWIRE_REMOTE",
                     "WAYLAND_DISPLAY", "GNOME_SETUP_DISPLAY", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN",
                     "GIO_LAUNCHED_DESKTOP_FILE", "GIO_LAUNCHED_DESKTOP_FILE_PID", "XDG_SESSION_ID", "INVOCATION_ID",
                     "JOURNAL_STREAM", "MANAGERPID", "SYSTEMD_EXEC_PID", "LD_PRELOAD", "LD_AUDIT", "GTK_MODULES",
                     "GTK3_MODULES", "NO_AT_BRIDGE", "NOTIFY_SOCKET", "MEMORY_PRESSURE_WATCH", "MEMORY_PRESSURE_WRITE")
SECRET = re.compile(r"(?:^|_)(?:PASSWORD|PASSWD|SECRET|TOKEN|APIKEY|API_KEY|ACCESS_KEY|AUTH|AUTHORIZATION|CREDENTIALS?)"
                    r"(?:_|$)", re.I)
SECRET_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.I)
OPENBOX = """<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc">
  <focus><focusNew>yes</focusNew><followMouse>no</followMouse></focus>
  <placement><policy>Smart</policy><center>yes</center></placement>
  <desktops><number>1</number></desktops>
  <keyboard>
    <keybind key="A-Tab"><action name="NextWindow"/></keybind>
    <keybind key="A-F4"><action name="Close"/></keybind>
  </keyboard>
  <mouse>
    <context name="Client">
      <mousebind button="Left" action="Press"><action name="Focus"/><action name="Raise"/></mousebind>
      <mousebind button="Middle" action="Press"><action name="Focus"/><action name="Raise"/></mousebind>
      <mousebind button="Right" action="Press"><action name="Focus"/><action name="Raise"/></mousebind>
    </context>
    <context name="Titlebar">
      <mousebind button="Left" action="Press"><action name="Focus"/><action name="Raise"/></mousebind>
      <mousebind button="Left" action="Drag"><action name="Move"/></mousebind>
    </context>
    <context name="Close"><mousebind button="Left" action="Click"><action name="Close"/></mousebind></context>
    <context name="Top Left Right Bottom TLCorner TRCorner BLCorner BRCorner">
      <mousebind button="Left" action="Drag"><action name="Resize"/></mousebind>
    </context>
  </mouse>
</openbox_config>
"""


def write_json(path, record):
    tmp = Path(path).with_name(f"{Path(path).name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(record, ensure_ascii=False))
    os.replace(tmp, path)


def base_env():
    return {k: v for k, v in os.environ.items() if k not in SESSION_VARIABLES and not SECRET.search(k)
            and not k.upper().endswith("_KEY") and not SECRET_URL.search(v)}


def scale_env(scale):
    """The interface scale for the toolkits that read it (gui_host.scale_env)."""
    whole = max(1, int(scale))
    return {"GDK_SCALE": str(whole), "GDK_DPI_SCALE": f"{scale / whole:.3f}", "QT_AUTO_SCREEN_SCALE_FACTOR": "0",
            "QT_SCALE_FACTOR": f"{scale:.3f}", "QT_ENABLE_HIGHDPI_SCALING": "1", "XCURSOR_SIZE": str(int(24 * scale))}


def sound_env(kind):
    """Where the program's sound goes: the agents' own graph with no device in it, the user's, or nowhere."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if kind == "user":
        return {"PULSE_SERVER": f"unix:{runtime}/pulse/native", "PIPEWIRE_RUNTIME_DIR": runtime}
    root = Path(runtime) / "opencode-browser-audio"
    if kind == "private" and (root / "pulse/native").exists():
        return {"PULSE_SERVER": f"unix:{root}/pulse/native", "PIPEWIRE_RUNTIME_DIR": str(root), "PIPEWIRE_REMOTE": "pipewire-0",
                "PULSE_CLIENTCONFIG": str(root / "pulse-client.conf"), "PULSE_SINK": "auto_null", "PIPEWIRE_NODE": "auto_null",
                "ALSA_CONFIG_PATH": str(root / "alsa-null.conf"), "SDL_AUDIODRIVER": "pulseaudio,dummy"}
    return {"PULSE_SERVER": "unix:/nonexistent", "PIPEWIRE_REMOTE": "/nonexistent", "SDL_AUDIODRIVER": "dummy"}


def bus_config(directory):
    services = directory / "bus-services"
    services.mkdir(exist_ok=True, mode=0o700)
    for folder in ("/usr/share/dbus-1/services", "/usr/local/share/dbus-1/services"):
        for name in SERVICES:
            source = Path(folder) / f"{name}.service"
            target = services / source.name
            if source.is_file() and not target.exists():
                target.symlink_to(source)
    path = directory / "bus.conf"
    path.write_text('<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" '
                    '"http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n<busconfig><type>session</type>'
                    f'<keep_umask/><listen>unix:path={directory}/bus.sock</listen><auth>EXTERNAL</auth>'
                    f'<servicedir>{services}</servicedir><policy context="default"><allow send_destination="*" '
                    'eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>\n')
    return path


def descendants(pid):
    """The processes under this one that still run."""
    parents = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                head = Path(f"/proc/{name}/stat").read_text().rsplit(")", 1)[1].split()
            except (OSError, IndexError):
                continue
            if head[0] not in "ZX":
                parents[int(name)] = int(head[1])
    found, level = [], [pid]
    while level:
        level = [p for p, parent in parents.items() if parent in level and p not in found]
        found += level
    return found


def comm(pid):
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def reap_except(keep):
    """Take in what lost its parent and ended; the children kept as such are waited for where they are watched."""
    for name in os.listdir("/proc"):
        if name.isdigit() and int(name) not in keep:
            try:
                head = Path(f"/proc/{name}/stat").read_text().rsplit(")", 1)[1].split()
                if head[0] == "Z" and int(head[1]) == os.getpid():
                    os.waitpid(int(name), os.WNOHANG)
            except (OSError, IndexError, ValueError):
                continue


def reap():
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except OSError:
        pass


class Log(threading.Thread):
    """The last of what a child says, in a file. (Its output went straight into the file before: a program that complains all
    the time filled the disk at a gigabyte a second.)"""

    def __init__(self, path, pipe):
        super().__init__(daemon=True)
        self.path, self.pipe = path, pipe
        self.lock, self.said, self.size, self.news = threading.Lock(), collections.deque(), 0, False

    def run(self):
        fd, written = self.pipe.fileno(), 0.0
        while True:
            try:
                if select.select([fd], [], [], LOG_EVERY if self.news else None)[0]:
                    more = os.read(fd, 1 << 16)
                    if not more:
                        break
                    with self.lock:
                        self.said.append(more)
                        self.size, self.news = self.size + len(more), True
                        while self.size - len(self.said[0]) >= LOG:
                            self.size -= len(self.said.popleft())
                    if len(more) >= 1 << 14:
                        time.sleep(len(more) / LOG_PACE)
            except (OSError, ValueError):
                break
            if self.news and time.monotonic() - written >= LOG_EVERY:
                self.write()
                written = time.monotonic()
        self.write()

    def write(self):
        with self.lock:
            said, self.news = b"".join(self.said)[-LOG:], False
        tmp = self.path.with_name(f"{self.path.name}.{threading.get_ident()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(said)
            os.replace(tmp, self.path)
        except OSError:                     # its directory is gone
            pass


class Host:
    def __init__(self, a):
        self.a, self.dir, self.children, self.record, self.logs = a, Path(a.dir), [], {}, {}
        self.ending = False

    def spawn(self, name, argv, env, cwd=None):
        p = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             cwd=cwd, start_new_session=True)
        self.logs[name] = Log(self.dir / f"{name}.log", p.stdout)
        self.logs[name].start()
        self.children.append((name, p))
        return p

    def note(self, **more):
        self.record.update(more)
        write_json(self.dir / "host.json", self.record)

    def stop(self, *_):
        """Stop the program and everything that was started for it, also what cut itself loose (this process takes in
        what loses its parent: subreaper)."""
        if self.ending:
            return
        self.ending = True
        for name, p in reversed(self.children):
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except OSError:
                    pass
        deadline = time.monotonic() + 5
        for name, p in reversed(self.children):
            try:
                p.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
        for sign in (signal.SIGTERM, signal.SIGKILL):
            left = descendants(os.getpid())
            for pid in left:
                try:
                    os.kill(pid, sign)
                except OSError:
                    pass
            until = time.monotonic() + 1.0
            while left and time.monotonic() < until and descendants(os.getpid()):
                time.sleep(0.05)
                reap()
        os._exit(0)

    def screen(self):
        """The nested X server on a free display number; another server may take the same one at the same time."""
        a = self.a
        host_env = {**base_env(), "DISPLAY": a.host_display, **({"XAUTHORITY": a.host_xauthority} if a.host_xauthority else {})}
        for number in DISPLAYS:
            socket = Path(f"/tmp/.X11-unix/X{number}")
            if socket.exists() or Path(f"/tmp/.X{number}-lock").exists():
                continue
            p = self.spawn("xephyr", ["Xephyr", f":{number}", "-screen", f"{a.width}x{a.height}", "-resizeable", "-title",
                                      a.title, "-nolisten", "tcp", "-noreset", "-no-host-grab", "-dpi",
                                      str(int(96 * a.scale))], host_env)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and p.poll() is None:
                if socket.exists():
                    time.sleep(0.15)
                    if p.poll() is None:
                        return f":{number}", p
                time.sleep(0.03)
            self.children.remove(("xephyr", p))
            if p.poll() is None:
                p.terminate()
        sys.exit("the program's screen did not come up")

    def run(self):
        a = self.a
        from cards import process_start
        self.note(pid=os.getpid(), start=process_start(os.getpid()))
        display, xephyr = self.screen()
        self.ours_only(display)
        runtime = self.dir / "runtime"
        runtime.mkdir(exist_ok=True, mode=0o700)
        env = {**base_env(), "DISPLAY": display, "XDG_RUNTIME_DIR": str(runtime), "GDK_BACKEND": "x11",
               "QT_QPA_PLATFORM": "xcb", "GTK_USE_PORTAL": "0", "XDG_SESSION_TYPE": "x11", "LIBGL_ALWAYS_SOFTWARE": "1",
               "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.dir}/bus.sock", "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
               "GNOME_ACCESSIBILITY": "1", "ACCESSIBILITY_ENABLED": "1", "CUDA_VISIBLE_DEVICES": "",
               "NVIDIA_VISIBLE_DEVICES": "void", "__GLX_VENDOR_LIBRARY_NAME": "mesa", "GALLIUM_DRIVER": "llvmpipe",
               **sound_env(a.sound), **scale_env(a.scale)}
        (self.dir / "openbox-rc.xml").write_text(OPENBOX)
        self.spawn("openbox", ["openbox", "--sm-disable", "--config-file", str(self.dir / "openbox-rc.xml")], env)
        if shutil.which("xcompmgr"):        # what is see-through or has a shadow (each menu of a GTK 4 program) is black around without it
            self.spawn("compositor", ["xcompmgr"], env)
        bus = self.spawn("bus", ["dbus-daemon", f"--config-file={bus_config(self.dir)}", "--nofork", "--nopidfile"], env)
        deadline = time.monotonic() + 5
        while not (self.dir / "bus.sock").exists() and bus.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.note(display=display, bus=f"unix:path={self.dir}/bus.sock", xephyr=xephyr.pid, windows=0)
        # Its own accessibility is on, on its own bus only: wait until IsEnabled is set so GTK3/LibreOffice enable ATK at startup.
        subprocess.run(["gdbus", "call", "--session", "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
                        "--method", "org.freedesktop.DBus.Properties.Set", "org.a11y.Status", "IsEnabled", "<true>"],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0, check=False)
        from cards import update_card
        update_card(self.dir, display=display, bus=f"unix:path={self.dir}/bus.sock", host_pid=os.getpid(),
                    host_start=process_start(os.getpid()))
        self.backdrop(display)
        time.sleep(0.1)
        app = self.spawn("app", a.app, env, cwd=a.cwd)
        self.watch(app, xephyr, display)
        self.stop()

    @staticmethod
    def ours_only(display):
        """Only programs of this user may connect. An X server that was given no authority file lets in whoever reaches its
        socket, other users' programs, too."""
        from Xlib import X
        from Xlib import display as xdisplay
        from Xlib.protocol import rq

        class Hosts(rq.Request):            # python-xlib's own knows no "local:" (xhost's FamilyLocalHost, 252)
            _request = rq.Struct(rq.Opcode(109), rq.Card8("mode"), rq.RequestLength(), rq.Card8("family"), rq.Pad(1),
                                 rq.LengthOf("host", 2), rq.List("host", rq.Card8Obj))
        try:
            d = xdisplay.Display(display)
            try:
                d.set_error_handler(lambda *_: None)
                user = b"localuser\0" + pwd.getpwuid(os.getuid()).pw_name.encode()
                Hosts(display=d.display, onerror=None, mode=X.HostInsert, family=X.FamilyServerInterpreted, host=user)
                Hosts(display=d.display, onerror=None, mode=X.HostDelete, family=252, host=b"")
                d.sync()
            finally:
                d.close()
        except Exception as error:  # noqa: BLE001 - its socket is as reachable as before
            print(f"access: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    def watch(self, app, xephyr, display):
        """Until the program is gone with all its windows, or its screen is."""
        shown, last, told, rest = False, time.monotonic(), None, LOOK
        d, self.main = None, None
        ends = {p: os.pidfd_open(p.pid) for p in (app, xephyr)}          # readable once it ended
        while not self.ending:
            self.follow(d, rest, ends.values())
            if xephyr.poll() is not None:
                self.said("app")
                write_json(self.dir / "app-exit.json", {"code": app.poll(), "ts": time.time(), "shown": shown, "screen": True})
                return
            if app.poll() is not None and app in ends:
                os.close(ends.pop(app))
            if d is None:
                d = self.look(display)
            count = self.windows(d) if d is not None else 0
            if count is None:
                d = None
                continue
            if count:
                shown, last = True, time.monotonic()
            if count != told:
                told = count
                self.note(windows=count)
            since = time.monotonic() - last
            closed = not count and shown and since > 0.3 and self.closing()        # and no window is left: it ends
            if closed or app.poll() is not None and not count and (since > LINGER or not self.others()):
                self.said("app")
                write_json(self.dir / "app-exit.json", {"code": app.poll(), "ts": time.time(), "shown": shown})
                if not shown:
                    time.sleep(1.0)         # whoever waits for its window reads why it did not come
                return
            # Its windows and its end are told; only what is not there yet, or no more, is looked for
            rest = IDLE if count and self.main is not None and app in ends else LOOK

    def said(self, name):
        """What a child that ended said is in its log."""
        log = self.logs.get(name)
        if log is not None:
            log.join(0.3)                   # what it started may go on and hold its output open
            log.write()

    def closing(self):
        """Whether the user just closed its tab (card_open.py)."""
        try:
            return time.time() - (self.dir / "closing").stat().st_mtime < CLOSING
        except OSError:
            return False

    @staticmethod
    def follow(d, seconds, ends=()):
        """Wait a moment, or until something changes (a window, the end of a process). When the screen got another size
        meanwhile (the panel did), its RandR is asked once: Xephyr brings what it says of its monitor up to date only then,
        and the window manager, told of the change by that, gives the window that fills the screen its new size (before, it
        kept the size of one change ago)."""
        from Xlib import X
        if d is None:
            time.sleep(seconds)
            return
        try:
            if not d.pending_events():
                select.select([d.fileno(), *ends], [], [], seconds)
            resized = False
            while d.pending_events():
                event = d.next_event()
                resized |= event.type == X.ConfigureNotify and event.window.id == d.screen().root.id
            if resized:
                d.screen().root.xrandr_get_screen_resources()
                d.sync()
        except Exception:  # noqa: BLE001 - the screen went away: seen by its process
            time.sleep(LOOK)

    @staticmethod
    def backdrop(display):
        """The screen's plain colour behind the program's windows: as the root's picture, which is where a compositor finds it."""
        from Xlib import X, Xatom
        from Xlib import display as xdisplay
        try:
            d = xdisplay.Display(display)
            root = d.screen().root
            colour = root.create_pixmap(1, 1, d.screen().root_depth)
            colour.fill_rectangle(colour.create_gc(foreground=int(BACKDROP[1:], 16)), 0, 0, 1, 1)
            root.change_attributes(background_pixmap=colour)
            root.change_property(d.intern_atom("_XROOTPMAP_ID"), Xatom.PIXMAP, 32, [colour.id])
            root.clear_area(0, 0, 0, 0)
            d.set_close_down_mode(X.RetainPermanent)            # it is there for as long as the screen is
            d.sync()
            d.close()
        except Exception:  # noqa: BLE001 - black then
            pass

    @staticmethod
    def look(display):
        from Xlib import X
        from Xlib import display as xdisplay
        try:
            d = xdisplay.Display(display)
            d.set_error_handler(lambda *_: None)
            root = d.screen().root
            root.change_attributes(event_mask=X.StructureNotifyMask | X.PropertyChangeMask)
            d.xrandr_query_version()
            root.xrandr_get_screen_resources()          # it may have got another size before this looked
            d.sync()
            return d
        except Exception:  # noqa: BLE001 - still starting
            return None

    def others(self):
        """What the program left running when it ended (it may have started what is to come, or go on without it)."""
        own = {p.pid for name, p in self.children if name != "app" and p.poll() is None}
        ours = set(own)
        for pid in own:
            ours |= set(descendants(pid))
        reap_except({p.pid for _, p in self.children})
        services = ("at-spi", "dbus-daemon", "dconf-service", "gvfsd")
        return [pid for pid in descendants(os.getpid()) if pid not in ours
                and not any(name in comm(pid) for name in services)]

    def windows(self, d):
        """How many windows the program has; its main one (the first) fills the screen, without a title bar of ours."""
        from Xlib import X
        try:
            value = d.screen().root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
            wids = [int(w) for w in value.value] if value else []
            if self.main not in wids:
                self.main = None
            if wids and self.main is None:
                self.main = next((w for w in wids if self.whole(d, w)), None)
                if self.main is not None:
                    self.fill(d, self.main)
            return len(wids)
        except Exception:  # noqa: BLE001 - the screen went away
            return None

    @staticmethod
    def whole(d, wid):
        """Whether a window is one that can fill the screen: no dialog, and not of one size only."""
        from Xlib import X, Xutil
        w = d.create_resource_object("window", wid)
        kind = w.get_full_property(d.intern_atom("_NET_WM_WINDOW_TYPE"), X.AnyPropertyType)
        if kind and d.intern_atom("_NET_WM_WINDOW_TYPE_NORMAL") not in list(kind.value) or w.get_wm_transient_for():
            return False
        hints = w.get_wm_normal_hints()
        return not (hints and hints.flags & Xutil.PMinSize and hints.flags & Xutil.PMaxSize and hints.min_width > 0
                    and (hints.min_width, hints.min_height) == (hints.max_width, hints.max_height))

    @staticmethod
    def fill(d, wid):
        from Xlib import X, protocol
        root, state = d.screen().root, d.intern_atom("_NET_WM_STATE")
        for first, second in (("_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"),
                              ("_OB_WM_STATE_UNDECORATED", None)):
            data = [1, d.intern_atom(first), d.intern_atom(second) if second else 0, 2, 0]
            root.send_event(protocol.event.ClientMessage(window=d.create_resource_object("window", wid), client_type=state,
                                                         data=(32, data)),
                            event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        d.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--host-display", required=True)
    ap.add_argument("--host-xauthority", default="")
    ap.add_argument("--width", type=int, default=1200)
    ap.add_argument("--height", type=int, default=900)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--sound", choices=("private", "user", "none"), default="private")
    ap.add_argument("--cwd", default=None)
    ap.add_argument("app", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    a.app = a.app[1:] if a.app and a.app[0] == "--" else a.app
    host = Host(a)
    ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)          # PR_SET_CHILD_SUBREAPER: see stop()
    signal.signal(signal.SIGTERM, host.stop)
    signal.signal(signal.SIGINT, host.stop)
    host.run()


if __name__ == "__main__":
    main()
