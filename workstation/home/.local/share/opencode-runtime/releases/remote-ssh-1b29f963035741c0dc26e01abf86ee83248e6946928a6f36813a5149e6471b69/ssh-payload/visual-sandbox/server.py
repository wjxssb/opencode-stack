#!/usr/bin/python3
"""Visual sandbox MCP: see and operate a terminal app (by default the OpenCode TUI) on a private,
invisible X server. Nothing appears on, focuses, or types into the user's desktop.

Each sandbox owns one Xvfb display and one kitty window. Screenshots are real pixels of that
window (real fonts, colors, wide characters); input goes through the sandbox's own X server
(mouse) and kitty remote control (text, keys). window_capture reads one window of the user's
desktop without raising or focusing it.
"""
import base64, io, json, os, re, shutil, signal, subprocess, sys, tempfile, threading, time, uuid

VERSION = "1.0.0"
OPENCODE = os.path.expanduser("~/.local/bin/opencode")
IDLE_SECONDS = 30 * 60
MAX_SANDBOXES = 4
DISPLAY_BASE = 340


class ToolError(Exception):
    def __init__(self, code, message, hint=None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def run(args, env=None, timeout=10, check=True, input=None):
    result = subprocess.run(args, env=env, timeout=timeout, capture_output=True, input=input)
    if check and result.returncode != 0:
        raise ToolError("COMMAND_FAILED", f"{args[0]} exited {result.returncode}: "
                        + result.stderr.decode(errors="replace").strip()[:400])
    return result.stdout.decode(errors="replace")


SERVER_ENV = dict(os.environ)
SCOPED = bool(shutil.which("systemd-run") and shutil.which("systemctl")) and \
    subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, timeout=10).returncode in (0, 1)
STATE_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(), "visual-sandbox")
# The only session services a private bus can start: settings (written under the isolated profile), accessibility
# and gvfs metadata. Everything else (keyring and secrets, accounts, address books, file indexers, portals,
# systemd) would reach the user's real data or session.
PRIVATE_BUS_SERVICES = {"ca.desrt.dconf", "org.a11y.Bus", "org.gtk.vfs.Daemon", "org.gtk.vfs.Metadata",
                        "org.gtk.GLib.PACRunner"}
# Variables that connect a program to the user's live session: never given to sandbox programs.
SESSION_VARIABLES = ("DBUS_SESSION_BUS_ADDRESS", "SESSION_MANAGER", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO",
                     "GNOME_KEYRING_CONTROL", "XAUTHORITY", "AT_SPI_BUS_ADDRESS", "PULSE_SERVER", "PIPEWIRE_REMOTE",
                     "WAYLAND_DISPLAY", "GNOME_SETUP_DISPLAY", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN",
                     "GIO_LAUNCHED_DESKTOP_FILE", "GIO_LAUNCHED_DESKTOP_FILE_PID", "XDG_SESSION_ID", "INVOCATION_ID",
                     "JOURNAL_STREAM", "MANAGERPID", "SYSTEMD_EXEC_PID")


def base_env():
    return {k: v for k, v in SERVER_ENV.items() if k not in SESSION_VARIABLES}


def gui_env(box, extra):
    """A graphical program's environment: the private screen, and on a private bus also a private runtime
    directory, so even $XDG_RUNTIME_DIR/bus, keyring and audio sockets lead nowhere outside the sandbox."""
    env = dict(base_env(), DISPLAY=f":{box.display}", **extra)
    if getattr(box, "bus", "private") == "private":
        runtime = os.path.join(box.root, "runtime")
        os.makedirs(runtime, mode=0o700, exist_ok=True)
        env["XDG_RUNTIME_DIR"] = runtime
    else:
        # A snap needs the user's bus and runtime directory for its confinement scope.
        env["DBUS_SESSION_BUS_ADDRESS"] = SERVER_ENV.get("DBUS_SESSION_BUS_ADDRESS", "")
    return env


def record_sandbox(box):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(os.path.join(STATE_DIR, box.id + ".json"), "w") as f:
        json.dump({"id": box.id, "owner_pid": os.getpid(), "owner_start": process_start(os.getpid()),
                   "root": box.root, "display": box.display}, f)


def forget_sandbox(box):
    try:
        os.unlink(os.path.join(STATE_DIR, box.id + ".json"))
    except OSError:
        pass


def process_start(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except OSError:
        return None


def sweep_orphans():
    """Stop sandboxes whose server is gone (killed, crashed): their scopes, private screens and files."""
    if not SCOPED:
        return []
    out = subprocess.run(["systemctl", "--user", "list-units", "--type=scope", "--all", "--plain", "--no-legend",
                          "visual-sandbox-*"], env=SERVER_ENV, capture_output=True, text=True, timeout=15).stdout
    ids = {m.group(1) for m in re.finditer(r"visual-sandbox-(sbx_[0-9a-f]+)-", out)}
    swept = []
    for sid in ids:
        if sid in SANDBOXES:
            continue
        path = os.path.join(STATE_DIR, sid + ".json")
        try:
            with open(path) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        owner = state.get("owner_pid")
        if owner and process_start(owner) == state.get("owner_start"):
            continue  # another live server owns it
        units = [u for u in out.split() if u.startswith(f"visual-sandbox-{sid}-")]
        subprocess.run(["systemctl", "--user", "stop", *units], env=SERVER_ENV, capture_output=True, timeout=30)
        if state.get("root", "").startswith(tempfile.gettempdir() + "/visual-sandbox-"):
            shutil.rmtree(state["root"], ignore_errors=True)
        try:
            os.unlink(path)
        except OSError:
            pass
        swept.append(sid)
    return swept


def is_snap(program):
    """Whether a program is a snap or a wrapper script that runs one."""
    path = shutil.which(program) or program
    real = os.path.realpath(path)
    if real.startswith("/snap/") or real == "/usr/bin/snap":
        return True
    try:
        with open(real, "rb") as f:
            head = f.read(2048)
        return head.startswith(b"#!") and b"/snap/bin/" in head
    except OSError:
        return False


def session_directory(session_id):
    """The project directory of an OpenCode session, read from the running service; None if unknown."""
    import urllib.request
    try:
        with open(os.path.expanduser("~/.local/state/opencode/service.json")) as f:
            service = json.load(f)
        request = urllib.request.Request(f"{service['url']}/api/session/{session_id}")
        request.add_header("Authorization", "Basic " + base64.b64encode(f"opencode:{service['password']}".encode()).decode())
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.load(response)
        data = body.get("data", body)
        return ((data.get("location") or {}).get("directory")) or data.get("directory")
    except Exception:
        return None


def free_display(start=DISPLAY_BASE):
    for n in range(max(start, DISPLAY_BASE), DISPLAY_BASE + 60):
        if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"):
            return n
    raise ToolError("NO_DISPLAY", "no free private X display number")


class Sandbox:
    def __init__(self, args):
        self.id = "sbx_" + uuid.uuid4().hex[:8]
        self.root = tempfile.mkdtemp(prefix=f"visual-sandbox-{self.id}-")
        os.chmod(self.root, 0o700)
        self.width = int(args.get("width", 1600))
        self.height = int(args.get("height", 1000))
        self.display = free_display()
        self.socket = os.path.join(self.root, "kitty.sock")
        self.procs = []
        self.touched = time.time()
        self.cls = "visual-sandbox-" + self.id
        self.env = dict(base_env(), DISPLAY=f":{self.display}", LIBGL_ALWAYS_SOFTWARE="1")
        self.title = args.get("title") or "visual sandbox"
        # gui: the program runs directly on the private screen (GTK, Qt, Electron, browsers), with its own
        # window manager and D-Bus session; terminal (default): inside a kitty window on that screen.
        self.gui = bool(args.get("gui"))
        if self.gui and not args.get("command"):
            raise ToolError("INVALID_ARGUMENT", "gui mode needs command, e.g. [\"gnome-text-editor\"]")
        self.command = self._command(args)
        try:
            self._start(args)
        except BaseException:
            self.close()
            raise

    def _command(self, args):
        command = args.get("command")
        if command:
            if not isinstance(command, list) or not all(isinstance(x, str) for x in command) or not command:
                raise ToolError("INVALID_ARGUMENT", "command must be a non-empty array of strings, e.g. [\"htop\"]")
            return command
        # Default: the OpenCode TUI attached to the user's running OpenCode service, so the agent
        # sees exactly what the user sees and can operate it.
        directory = args.get("directory") or (args.get("session") and session_directory(args["session"])) \
            or os.path.expanduser("~")
        args["directory"] = directory
        command = [OPENCODE, directory]
        if args.get("session"):
            command += ["--session", args["session"]]
        return command

    def spawn(self, name, argv, env, *, cwd=None, log=None, memory_max=None, stdin=None):
        """Start one sandbox process. With systemd it gets its own scope (visual-sandbox-<id>-<name>), so closing
        the sandbox, or the startup sweep after a crashed server, stops it with every descendant, including
        daemons that detached into their own session. env is exactly the environment the program sees."""
        out = log if log is not None else subprocess.DEVNULL
        if SCOPED:
            unit = f"visual-sandbox-{self.id}-{name}"
            props = ["-p", f"MemoryMax={memory_max}"] if memory_max else []
            # systemd-run talks to the user manager with the server's environment; /usr/bin/env -i then gives
            # the program only its own.
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", *props, "--",
                    "/usr/bin/env", "-i", *[f"{k}={v}" for k, v in env.items()], *argv]
            self.units.append(unit)
            env = SERVER_ENV
        return subprocess.Popen(argv, env=env, cwd=cwd, stdout=out, stderr=out, stdin=stdin, start_new_session=True)

    def _start(self, args):
        self.units = []
        record_sandbox(self)
        screen = f"{self.width}x{self.height}x24" if self.gui else f"{self.width + 40}x{self.height + 40}x24"
        for attempt in range(6):
            log = open(os.path.join(self.root, "xvfb.log"), "wb")
            xvfb = self.spawn("xvfb", ["Xvfb", f":{self.display}", "-screen", "0", screen, "-nolisten", "tcp"],
                              base_env(), log=log, memory_max="1G")
            deadline = time.time() + 10
            while not os.path.exists(f"/tmp/.X11-unix/X{self.display}") and xvfb.poll() is None and time.time() < deadline:
                time.sleep(0.05)
            if xvfb.poll() is None and os.path.exists(f"/tmp/.X11-unix/X{self.display}"):
                self.procs.append(xvfb)
                break
            # Another server took this display number between the check and the start: take the next one.
            self.display = free_display(self.display + 1)
            self.env["DISPLAY"] = f":{self.display}"
        else:
            raise ToolError("XVFB_FAILED", "the private X server did not start", self._tail("xvfb.log") or None)
        cwd = args.get("cwd") or args.get("directory") or os.path.expanduser("~")
        if not os.path.isdir(cwd):
            raise ToolError("INVALID_ARGUMENT", f"cwd does not exist: {cwd}")
        if self.gui:
            return self._start_gui(args, cwd)
        font = float(args.get("font_size", 13))
        log = open(os.path.join(self.root, "kitty.log"), "wb")
        kitty = self.spawn("terminal",
            ["kitty", "--class", self.cls, "--title", self.title, "--listen-on", "unix:" + self.socket,
             "-o", "allow_remote_control=socket-only", "-o", f"font_size={font}",
             "-o", "remember_window_size=no", "-o", f"initial_window_width={self.width}",
             "-o", f"initial_window_height={self.height}", "-o", "confirm_os_window_close=0",
             "-o", "enable_audio_bell=no", "-o", "cursor_blink_interval=0", "-o", "placement_strategy=top-left",
             "-o", "window_padding_width=0", "-o", "hide_window_decorations=yes", "--"] + self.command,
            self.env, cwd=cwd, log=log, memory_max=args.get("memory_max", "4G"))
        self.procs.append(kitty)
        deadline = time.time() + 20
        self.window = None
        while time.time() < deadline:
            if kitty.poll() is not None:
                raise ToolError("TERMINAL_EXITED", "the terminal exited during startup: " + self._tail("kitty.log"))
            out = run(["xdotool", "search", "--class", self.cls], env=self.env, check=False)
            ids = [x for x in out.split() if x.isdigit()]
            if ids and os.path.exists(self.socket):
                self.window = int(ids[-1])
                break
            time.sleep(0.1)
        if not self.window:
            raise ToolError("TERMINAL_TIMEOUT", "the terminal window did not appear within 20 s")
        run(["xdotool", "windowmove", str(self.window), "0", "0"], env=self.env, check=False)
        run(["xdotool", "windowsize", str(self.window), str(self.width), str(self.height)], env=self.env, check=False)
        run(["xdotool", "windowfocus", "--sync", str(self.window)], env=self.env, check=False)

    def _start_gui(self, args, cwd):
        self.window = None  # the whole private screen is the view
        self.app_log = "app.log"
        if shutil.which("openbox"):
            wm = self.spawn("wm", ["openbox", "--sm-disable"], gui_env(self, {}), memory_max="256M")
            self.procs.append(wm)
            time.sleep(0.3)
        log = open(os.path.join(self.root, self.app_log), "wb")
        self.bus = "user" if args.get("bus") == "user" or is_snap(self.command[0]) else "private"
        env = gui_env(self, {"GDK_BACKEND": "x11", "QT_QPA_PLATFORM": "xcb", "GTK_USE_PORTAL": "0", "XDG_SESSION_TYPE": "x11"})
        if args.get("profile", "isolated") == "isolated":
            # The app reads and writes its own settings, recent files and session state here, never the user's.
            for name in ("config", "data", "state", "cache"):
                os.makedirs(os.path.join(self.root, "profile", name), exist_ok=True)
            env.update(XDG_CONFIG_HOME=os.path.join(self.root, "profile/config"),
                       XDG_DATA_HOME=os.path.join(self.root, "profile/data"),
                       XDG_STATE_HOME=os.path.join(self.root, "profile/state"),
                       XDG_CACHE_HOME=os.path.join(self.root, "profile/cache"))
        # A private session bus keeps single-instance apps from handing the launch to their copy on the
        # user's desktop. It offers every installed service except the desktop portals, which only work under
        # the user's GNOME session and otherwise stall GTK apps for the 25 s D-Bus timeout.
        # Snap apps must ask systemd on the user's own bus for their confinement scope; they run on that bus
        # (separate browser profiles keep them apart from the desktop copies).
        command = (["dbus-run-session", "--config-file", self._bus_config(), "--"]
                   if self.bus == "private" and shutil.which("dbus-run-session") else []) + self.command
        self.app = self.spawn("app", command, env, cwd=cwd, log=log, memory_max=args.get("memory_max", "4G"))
        self.app_procs = [self.app]
        deadline = time.time() + float(args.get("startup_seconds", 10)) + 10
        while time.time() < deadline:
            if self.windows():
                return
            if self.app.poll() is not None and not self.windows():
                raise ToolError("APP_EXITED", "the program exited before showing a window on the private screen. "
                                "If it is a single-instance app already open on the desktop, give it a separate profile "
                                "(e.g. firefox --no-remote --profile DIR, chrome --user-data-dir=DIR).",
                                self._tail(self.app_log) or None)
            time.sleep(0.2)
        raise ToolError("APP_TIMEOUT", "no window appeared on the private screen", self._tail(self.app_log) or None)

    def _bus_config(self):
        root = os.path.join(self.root, "bus")
        services = os.path.join(root, "services")
        os.makedirs(services, exist_ok=True)
        for directory in ("/usr/share/dbus-1/services", "/usr/local/share/dbus-1/services"):
            if not os.path.isdir(directory):
                continue
            for name in os.listdir(directory):
                if name.removesuffix(".service") in PRIVATE_BUS_SERVICES and not os.path.exists(os.path.join(services, name)):
                    os.symlink(os.path.join(directory, name), os.path.join(services, name))
        path = os.path.join(root, "session.conf")
        with open(path, "w") as f:
            f.write('<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" '
                    '"http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n<busconfig><type>session</type>'
                    '<keep_umask/><listen>unix:tmpdir=/tmp</listen><auth>EXTERNAL</auth>'
                    f'<servicedir>{services}</servicedir><policy context="default"><allow send_destination="*" '
                    'eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>\n')
        return path

    def windows(self):
        """The app windows on the private screen (the window manager's client list): id, title, geometry."""
        from Xlib import X, display
        d = display.Display(f":{self.display}")
        try:
            prop = d.screen().root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
            ids = [str(w) for w in (prop.value if prop else [])]
        finally:
            d.close()
        if not ids and not shutil.which("openbox"):
            out = run(["xdotool", "search", "--onlyvisible", "--name", ""], env=self.env, check=False)
            ids = [x for x in out.split() if x.isdigit()]
        rows = []
        for wid in ids:
            name = run(["xdotool", "getwindowname", wid], env=self.env, check=False).strip()
            geo = run(["xdotool", "getwindowgeometry", "--shell", wid], env=self.env, check=False)
            g = dict(line.split("=", 1) for line in geo.splitlines() if "=" in line)
            w, h = int(g.get("WIDTH", 0)), int(g.get("HEIGHT", 0))
            if w > 1 and h > 1:
                rows.append({"window": int(wid), "title": name, "x": int(g.get("X", 0)), "y": int(g.get("Y", 0)),
                             "width": w, "height": h})
        return rows

    def _tail(self, name):
        try:
            with open(os.path.join(self.root, name), "rb") as f:
                return f.read()[-600:].decode(errors="replace").strip()
        except OSError:
            return ""

    def alive(self):
        # A GUI launcher may fork and exit; the sandbox lives while its screen does.
        return all(p.poll() is None for p in self.procs)

    def check(self):
        self.touched = time.time()
        if not self.alive():
            raise ToolError("SANDBOX_EXITED", f"sandbox {self.id} is no longer running "
                            "(the app exited or was closed). Open a new one with sandbox_open.",
                            self._tail("kitty.log") or None)

    def kitty(self, *args, input=None, timeout=10):
        return run(["kitty", "@", "--to", "unix:" + self.socket] + list(args), env=self.env,
                   timeout=timeout, input=input)

    def grid(self):
        info = json.loads(self.kitty("ls"))
        win = info[0]["tabs"][0]["windows"][0]
        return int(win["columns"]), int(win["lines"])

    def geometry(self):
        if self.gui:
            return self.width, self.height
        from Xlib import display
        d = display.Display(f":{self.display}")
        try:
            g = d.create_resource_object("window", self.window).get_geometry()
            return g.width, g.height
        finally:
            d.close()

    def capture(self):
        from Xlib import X, display
        from PIL import Image
        d = display.Display(f":{self.display}")
        try:
            w = d.screen().root if self.gui else d.create_resource_object("window", self.window)
            g = w.get_geometry()
            raw = w.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
            return Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX")
        finally:
            d.close()

    def fingerprint(self):
        """What changes when the view changes: terminal text, or a small grayscale copy of the screen."""
        if not self.gui:
            return self.text()
        return self.capture().convert("L").resize((160, 100)).tobytes()

    def text(self, ansi=False):
        if self.gui:
            raise ToolError("NOT_A_TERMINAL", "a gui sandbox has no text grid; read the screenshot. Windows: "
                            + json.dumps(self.windows(), ensure_ascii=False))
        args = ["get-text", "--extent", "screen"] + (["--ansi"] if ansi else [])
        return self.kitty(*args)

    def cell(self):
        cols, rows = self.grid()
        w, h = self.geometry()
        return cols, rows, w / cols, h / rows

    def close(self):
        units = getattr(self, "units", [])
        if units:
            subprocess.run(["systemctl", "--user", "stop", "--no-block", *[u + ".scope" for u in units]],
                           env=SERVER_ENV, capture_output=True, timeout=15)
        forget_sandbox(self)
        app = getattr(self, "app", None)
        if app is not None and app.poll() is None:
            try:
                os.killpg(app.pid, signal.SIGTERM)
            except OSError:
                pass
        for p in reversed(self.procs):
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except OSError:
                    pass
        for p in reversed(self.procs):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
        shutil.rmtree(self.root, ignore_errors=True)


SANDBOXES = {}
LOCK = threading.Lock()


def get(args):
    sid = args.get("sandbox_id")
    if not sid:
        if len(SANDBOXES) == 1:
            return next(iter(SANDBOXES.values()))
        raise ToolError("INVALID_ARGUMENT", "sandbox_id is required" + (
            f"; open sandboxes: {', '.join(SANDBOXES)}" if SANDBOXES else "; open one with sandbox_open first"))
    box = SANDBOXES.get(sid)
    if not box:
        raise ToolError("UNKNOWN_SANDBOX", f"no sandbox {sid}"
                        + (f"; open sandboxes: {', '.join(SANDBOXES)}" if SANDBOXES else "; open one with sandbox_open"))
    box.check()
    return box


def png(image, max_side=None):
    if max_side and max(image.size) > max_side:
        scale = max_side / max(image.size)
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    buf = io.BytesIO()
    image.save(buf, "PNG", optimize=True)
    return {"type": "image", "data": base64.b64encode(buf.getvalue()).decode(), "mimeType": "image/png"}, image.size


def numbered(text, start=0, end=None):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    end = len(lines) if end is None else min(end, len(lines))
    width = len(str(max(end - 1, 0)))
    return "\n".join(f"{str(i).rjust(width)}│{lines[i]}" for i in range(start, end))


def settle(box, quiet_ms=250, limit_ms=2500):
    """Wait until the screen stops changing (or limit), so a screenshot shows the result of input."""
    deadline = time.time() + limit_ms / 1000
    last, since = None, time.time()
    while time.time() < deadline:
        current = box.fingerprint()
        if current != last:
            last, since = current, time.time()
        elif (time.time() - since) * 1000 >= quiet_ms:
            return True
        time.sleep(0.05)
    return False


def observation(box, args, after=None):
    """The standard result after any action: what changed, plus an optional screenshot."""
    stable = settle(box)
    content = []
    note = {"sandbox_id": box.id, "mode": "gui" if box.gui else "terminal", "screen_settled": stable}
    if box.gui:
        note["windows"] = box.windows()
        code = box.app.poll()
        # A launcher that forks may exit 0 while its window stays; no window and an exit is the app being gone.
        note["app"] = {"running": code is None or bool(note["windows"]), **({"exit_code": code} if code is not None else {})}
        if code is not None and not note["windows"]:
            note["app"]["log_tail"] = box._tail(box.app_log)[-300:]
    else:
        cols, rows, cw, ch = box.cell()
        note.update(grid={"columns": cols, "rows": rows}, cell_pixels={"width": round(cw, 2), "height": round(ch, 2)})
    if after:
        note.update(after)
    if args.get("screenshot", True):
        image = box.capture()
        part, size = png(image, args.get("max_side"))
        note["image"] = {"width": size[0], "height": size[1], "source_width": image.width, "source_height": image.height}
        content.append(part)
    if args.get("include_text", False) and not box.gui:
        content.insert(0, {"type": "text", "text": numbered(box.text())})
    content.insert(0, {"type": "text", "text": json.dumps(note, ensure_ascii=False)})
    return content


def mouse_target(box):
    """Terminal sandboxes address the kitty window; a gui sandbox, the whole private screen."""
    return [] if box.gui else ["--window", str(box.window)]


def point(box, args):
    """Pixel coordinates in the screenshot, or a terminal cell (row/column, 0-based)."""
    if box.gui and ("row" in args or "column" in args):
        raise ToolError("INVALID_ARGUMENT", "a gui sandbox is addressed in screenshot pixels: give x and y")
    if "row" in args or "column" in args:
        cols, rows, cw, ch = box.cell()
        if "row" not in args or "column" not in args:
            raise ToolError("INVALID_ARGUMENT", "give both row and column (0-based cells), or x and y pixels")
        r, c = int(args["row"]), int(args["column"])
        if not (0 <= r < rows and 0 <= c < cols):
            raise ToolError("OUT_OF_BOUNDS", f"cell ({r},{c}) is outside the {cols}x{rows} grid")
        return int((c + 0.5) * cw), int((r + 0.5) * ch)
    if "x" in args and "y" in args:
        x, y = int(args["x"]), int(args["y"])
        scale = float(args.get("image_scale", 1)) or 1
        x, y = int(x / scale), int(y / scale)
        w, h = box.geometry()
        if not (0 <= x < w and 0 <= y < h):
            raise ToolError("OUT_OF_BOUNDS", f"({x},{y}) is outside the {w}x{h} window")
        return x, y
    raise ToolError("INVALID_ARGUMENT", "give a target: x and y (screenshot pixels) or row and column (cells)")


KEY_ALIASES = {"enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab",
               "backspace": "BackSpace", "delete": "Delete", "up": "Up", "down": "Down", "left": "Left",
               "right": "Right", "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
               "space": "space", "insert": "Insert"}
MODS = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift", "super": "super", "meta": "alt", "cmd": "super"}


def xkey(chord):
    parts = [p for p in re.split(r"\+", chord.strip()) if p]
    if not parts:
        raise ToolError("INVALID_ARGUMENT", f"empty key chord {chord!r}")
    *mods, key = parts
    out = []
    for m in mods:
        if m.lower() not in MODS:
            raise ToolError("INVALID_ARGUMENT", f"unknown modifier {m!r} in {chord!r}; use ctrl, alt, shift or super")
        out.append(MODS[m.lower()])
    k = KEY_ALIASES.get(key.lower())
    if k is None:
        if re.fullmatch(r"[Ff]([1-9]|1[0-2])", key):
            k = key.upper()
        elif len(key) == 1:
            k = key
        else:
            k = key  # an X keysym such as KP_Enter
    return "+".join(out + [k])


def t_open(args):
    sweep_orphans()
    with LOCK:
        for sid in [s for s, b in SANDBOXES.items() if not b.alive()]:
            SANDBOXES.pop(sid).close()
        if len(SANDBOXES) >= MAX_SANDBOXES:
            raise ToolError("TOO_MANY_SANDBOXES", f"{len(SANDBOXES)} sandboxes are open; close one with sandbox_close")
    box = Sandbox(args)
    with LOCK:
        SANDBOXES[box.id] = box
    wait = float(args.get("startup_seconds", 4))
    time.sleep(min(max(wait, 0), 20))
    box.check()
    return observation(box, args, {"opened": True, "command": box.command, "display": f":{box.display}",
                                   "visible_on_user_desktop": False})


def t_screenshot(args):
    box = get(args)
    image = box.capture()
    region = args.get("region")
    if region:
        x, y = int(region.get("x", 0)), int(region.get("y", 0))
        w, h = int(region.get("width", image.width - x)), int(region.get("height", image.height - y))
        image = image.crop((x, y, min(image.width, x + w), min(image.height, y + h)))
    scale = float(args.get("scale", 1))
    if scale != 1:
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    part, size = png(image, args.get("max_side"))
    note = {"sandbox_id": box.id, "image": {"width": size[0], "height": size[1]}}
    if box.gui:
        note["windows"] = box.windows()
    else:
        cols, rows, cw, ch = box.cell()
        note.update(grid={"columns": cols, "rows": rows}, cell_pixels={"width": round(cw, 2), "height": round(ch, 2)})
    content = [{"type": "text", "text": json.dumps(note, ensure_ascii=False)}, part]
    if args.get("include_text") and not box.gui:
        content.insert(1, {"type": "text", "text": numbered(box.text())})
    return content


def t_text(args):
    box = get(args)
    text = box.text(ansi=bool(args.get("ansi")))
    start, end = args.get("start_row", 0), args.get("end_row")
    return [{"type": "text", "text": numbered(text, int(start), None if end is None else int(end))}]


def t_click(args):
    box = get(args)
    x, y = point(box, args)
    button = {"left": "1", "middle": "2", "right": "3"}.get(args.get("button", "left"))
    if not button:
        raise ToolError("INVALID_ARGUMENT", "button must be left, middle or right")
    count = int(args.get("count", 1))
    w = str(box.window)
    run(["xdotool", "mousemove", *mouse_target(box), str(x), str(y)], env=box.env)
    time.sleep(0.05)
    run(["xdotool", "click", "--repeat", str(count), "--delay", "80", button], env=box.env)
    return observation(box, args, {"clicked": {"x": x, "y": y, "button": args.get("button", "left"), "count": count}})


def t_move(args):
    box = get(args)
    x, y = point(box, args)
    run(["xdotool", "mousemove", *mouse_target(box), str(x), str(y)], env=box.env)
    return observation(box, args, {"hover": {"x": x, "y": y}})


def t_scroll(args):
    box = get(args)
    x, y = point(box, args) if any(k in args for k in ("x", "row")) else (box.geometry()[0] // 2, box.geometry()[1] // 2)
    direction = args.get("direction", "down")
    button = {"up": "4", "down": "5", "left": "6", "right": "7"}.get(direction)
    if not button:
        raise ToolError("INVALID_ARGUMENT", "direction must be up, down, left or right")
    amount = max(1, min(int(args.get("amount", 3)), 50))
    run(["xdotool", "mousemove", *mouse_target(box), str(x), str(y)], env=box.env)
    run(["xdotool", "click", "--repeat", str(amount), "--delay", "30", button], env=box.env)
    return observation(box, args, {"scrolled": {"direction": direction, "amount": amount}})


def t_type(args):
    box = get(args)
    text = args.get("text")
    if not isinstance(text, str) or text == "":
        raise ToolError("INVALID_ARGUMENT", "text must be a non-empty string")
    method = "kitty"
    if not box.gui:
        # Bracketed paste is the app's decision; send-text delivers exactly these characters,
        # including CJK and emoji, without depending on the X keyboard layout.
        box.kitty("send-text", "--stdin", input=text.encode())
    elif text.isascii() and args.get("method") != "paste":
        method = "keys"
        run(["xdotool", "type", "--delay", "12", "--", text], env=box.env, timeout=60)
    else:
        # Non-ASCII text through key events depends on keymaps; the private clipboard plus ctrl+v does not.
        method = "paste"
        clip = subprocess.Popen(["xclip", "-selection", "clipboard", "-i"], env=box.env, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        clip.stdin.write(text.encode()); clip.stdin.close()
        box.procs.insert(1, clip)
        time.sleep(0.1)
        run(["xdotool", "key", "--clearmodifiers", "ctrl+v"], env=box.env)
    if args.get("submit"):
        time.sleep(0.1)
        if box.gui:
            run(["xdotool", "key", "Return"], env=box.env)
        else:
            box.kitty("send-key", "enter")
    return observation(box, args, {"typed_characters": len(text), "method": method, "submitted": bool(args.get("submit"))})


def t_key(args):
    box = get(args)
    keys = args.get("keys")
    if isinstance(keys, str):
        keys = [keys]
    if not keys or not all(isinstance(k, str) for k in keys):
        raise ToolError("INVALID_ARGUMENT", "keys must be a chord like \"ctrl+p\" or a list like [\"Escape\", \"enter\"]")
    if not box.gui:
        run(["xdotool", "windowfocus", "--sync", str(box.window)], env=box.env, check=False)
    for k in keys:
        run(["xdotool", "key", "--clearmodifiers", xkey(k)], env=box.env)
        time.sleep(0.06)
    return observation(box, args, {"keys": keys})


def t_resize(args):
    box = get(args)
    if box.gui:
        raise ToolError("NOT_SUPPORTED", "a gui sandbox's screen size is fixed; open a new one with width/height "
                        "(the app's own window can be resized with its controls or keys)")
    w, h = int(args["width"]), int(args["height"])
    if not (320 <= w <= 3800 and 200 <= h <= 2400):
        raise ToolError("OUT_OF_BOUNDS", "width must be 320-3800 and height 200-2400 pixels")
    if w > box.width + 40 or h > box.height + 40:
        raise ToolError("OUT_OF_BOUNDS", f"this sandbox's screen is {box.width + 40}x{box.height + 40}; "
                        "open a new sandbox with a larger width/height to grow beyond it")
    run(["xdotool", "windowsize", str(box.window), str(w), str(h)], env=box.env)
    return observation(box, args, {"resized": {"width": w, "height": h}})


def t_clipboard(args):
    box = get(args)
    if "image_path" in args:
        path = os.path.expanduser(args["image_path"])
        if not os.path.isfile(path):
            raise ToolError("INVALID_ARGUMENT", f"image_path does not exist: {path}")
        mime = "image/png" if path.lower().endswith(".png") else "image/jpeg" if re.search(r"\.jpe?g$", path, re.I) else None
        if not mime:
            raise ToolError("INVALID_ARGUMENT", "image_path must be a .png or .jpg file")
        with open(path, "rb") as f:
            data = f.read()
        proc = subprocess.Popen(["xclip", "-selection", "clipboard", "-t", mime, "-i"], env=box.env,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        proc.stdin.write(data)
        proc.stdin.close()
        box.procs.insert(1, proc)  # xclip serves the selection until it is replaced
        return [{"type": "text", "text": json.dumps({"sandbox_id": box.id, "clipboard": mime, "bytes": len(data),
                                                     "next": "paste with sandbox_key ctrl+v (or the app's paste key)"})}]
    text = args.get("text")
    if not isinstance(text, str):
        raise ToolError("INVALID_ARGUMENT", "give text or image_path")
    proc = subprocess.Popen(["xclip", "-selection", "clipboard", "-i"], env=box.env, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    proc.stdin.write(text.encode())
    proc.stdin.close()
    box.procs.insert(1, proc)
    return [{"type": "text", "text": json.dumps({"sandbox_id": box.id, "clipboard": "text/plain", "characters": len(text)})}]


def t_wait(args):
    box = get(args)
    timeout = min(float(args.get("timeout_seconds", 15)), 120)
    want, gone = args.get("text"), args.get("absent")
    window_title = args.get("window_title")
    if window_title:
        deadline = time.time() + timeout
        while time.time() < deadline:
            box.check()
            if any(window_title.lower() in w["title"].lower() for w in box.windows()):
                return observation(box, args, {"waited": "window_appeared"})
            time.sleep(0.2)
        raise ToolError("WAIT_TIMEOUT", f"no window titled like {window_title!r} within {timeout:g} s",
                        observation(box, args, {"waited": "timeout"}))
    if box.gui and (want or gone):
        raise ToolError("INVALID_ARGUMENT", "a gui sandbox has no text to match; wait with window_title, "
                        "or with neither for the screen to settle")
    if not want and not gone:
        stable = settle(box, quiet_ms=int(args.get("quiet_ms", 600)), limit_ms=int(timeout * 1000))
        return observation(box, args, {"waited": "screen_settled" if stable else "timeout_still_changing"})
    deadline = time.time() + timeout
    while time.time() < deadline:
        box.check()
        screen = box.text()
        if (not want or want in screen) and (not gone or gone not in screen):
            return observation(box, args, {"waited": "condition_met"})
        time.sleep(0.2)
    content = observation(box, dict(args, include_text=True), {"waited": "timeout",
                          "condition": {"text": want, "absent": gone}})
    raise ToolError("WAIT_TIMEOUT", f"condition not met within {timeout:g} s; the current screen is attached",
                    content)


def t_list(args):
    rows = [{"sandbox_id": b.id, "command": b.command, "alive": b.alive(), "display": f":{b.display}",
             "idle_seconds": int(time.time() - b.touched)} for b in SANDBOXES.values()]
    return [{"type": "text", "text": json.dumps({"sandboxes": rows})}]


def t_close(args):
    sid = args.get("sandbox_id")
    targets = list(SANDBOXES) if sid == "all" else [sid] if sid else list(SANDBOXES)[:1] if len(SANDBOXES) == 1 else []
    if not targets:
        raise ToolError("INVALID_ARGUMENT", "sandbox_id is required (or \"all\")")
    closed = []
    for s in targets:
        box = SANDBOXES.pop(s, None)
        if box:
            box.close()
            closed.append(s)
    if not closed:
        raise ToolError("UNKNOWN_SANDBOX", f"no sandbox {sid}")
    return [{"type": "text", "text": json.dumps({"closed": closed})}]


def desktop_windows(args):
    from Xlib import display, X
    d = display.Display(os.environ.get("DISPLAY") or ":0")
    try:
        root = d.screen().root
        net_list = d.intern_atom("_NET_CLIENT_LIST")
        name_atom, utf8 = d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING")
        prop = root.get_full_property(net_list, X.AnyPropertyType)
        rows = []
        for wid in (prop.value if prop else []):
            w = d.create_resource_object("window", wid)
            try:
                n = w.get_full_property(name_atom, utf8)
                title = n.value.decode(errors="replace") if n else (w.get_wm_name() or "")
                wm_class = w.get_wm_class() or ("", "")
                attrs = w.get_attributes()
                g = w.get_geometry()
            except Exception:
                continue
            rows.append({"window_id": hex(wid), "title": title, "class": wm_class[1], "width": g.width,
                         "height": g.height, "mapped": attrs.map_state == X.IsViewable})
        return rows
    finally:
        d.close()


def t_windows(args):
    rows = desktop_windows(args)
    q = (args.get("query") or "").lower()
    if q:
        rows = [r for r in rows if q in r["title"].lower() or q in r["class"].lower()]
    return [{"type": "text", "text": json.dumps({"windows": rows}, ensure_ascii=False)}]


def t_window_capture(args):
    """One real desktop window's pixels, read from its compositor buffer: never raised or focused."""
    from Xlib import X, display, error as xerror
    from PIL import Image
    rows = desktop_windows(args)
    wid = args.get("window_id")
    if wid:
        match = [r for r in rows if r["window_id"] == (wid if str(wid).startswith("0x") else hex(int(wid)))]
    else:
        q = (args.get("query") or "").lower()
        if not q:
            raise ToolError("INVALID_ARGUMENT", "give window_id or query (a title/class substring); list with desktop_windows")
        match = [r for r in rows if q in r["title"].lower() or q in r["class"].lower()]
    if not match:
        raise ToolError("NO_WINDOW", "no desktop window matches", "list windows with desktop_windows")
    if len(match) > 1 and not wid:
        raise ToolError("AMBIGUOUS_WINDOW", f"{len(match)} windows match; pass one window_id",
                        [{"type": "text", "text": json.dumps(match, ensure_ascii=False)}])
    row = match[0]
    if not row["mapped"]:
        raise ToolError("WINDOW_NOT_VISIBLE", "the window is minimized or unmapped; its pixels are not available "
                        "without restoring it, which this tool never does")
    d = display.Display(os.environ.get("DISPLAY") or ":0")
    try:
        w = d.create_resource_object("window", int(row["window_id"], 16))
        g = w.get_geometry()
        try:
            from Xlib.ext import composite
            pixmap = w.composite_name_window_pixmap()
            drawable = pixmap
        except Exception:
            drawable = w
        try:
            raw = drawable.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
        except xerror.XError:
            raw = w.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
        image = Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX")
    finally:
        d.close()
    part, size = png(image, args.get("max_side", 2000))
    return [{"type": "text", "text": json.dumps(dict(row, image={"width": size[0], "height": size[1]},
                                                     focused_or_raised=False), ensure_ascii=False)}, part]


S = {"type": "string"}
I = {"type": "integer"}
ID = {"sandbox_id": {"type": "string", "description": "From sandbox_open. May be omitted when exactly one sandbox is open."}}
SHOT = {"screenshot": {"type": "boolean", "default": True, "description": "Attach a screenshot of the result (default true)."},
        "include_text": {"type": "boolean", "default": False, "description": "Also return the screen as numbered text rows."},
        "max_side": {"type": "integer", "minimum": 200, "description": "Downscale the screenshot so its longer side is at most this many pixels."}}
TARGET = {"x": {**I, "description": "Pixel x in the screenshot"}, "y": {**I, "description": "Pixel y in the screenshot"},
          "image_scale": {"type": "number", "description": "If x/y come from a downscaled screenshot, its scale (image width / source width)."},
          "row": {**I, "description": "Terminal row, 0-based (from include_text numbering)"},
          "column": {**I, "description": "Terminal column, 0-based"}}


def obj(props, required=()):
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


TOOLS = {
    "sandbox_open": (t_open, "Open a private, invisible screen with an app on it and return its first screenshot: computer "
        "use that never appears on, focuses or types into the user's desktop. Default app: the OpenCode TUI attached to the "
        "user's running OpenCode service (the real UI the user sees); give session to open a specific session. command runs "
        "any terminal program in a terminal; with gui=true, command runs a graphical app (GTK, Qt, Electron, a browser) "
        "directly on the private screen with its own window manager and session bus. Then click, type, press keys and scroll "
        "by screenshot pixels; every action returns a fresh screenshot. Close it with sandbox_close when done.",
        obj({"directory": {**S, "description": "Project directory for the OpenCode TUI (default: current directory)"},
             "session": {**S, "description": "OpenCode session ID to open"},
             "command": {"type": "array", "items": S, "description": "Run this program instead of OpenCode, e.g. [\"htop\"] or, with gui, [\"gnome-text-editor\", \"/tmp/a.txt\"]"},
             "bus": {"enum": ["private", "user"], "description": "gui only: session bus for the app; private (default, snaps use user automatically) keeps single-instance apps from reaching their desktop copy"},
             "profile": {"enum": ["isolated", "user"], "default": "isolated", "description": "gui only: isolated (default) gives the app its own settings, recent files and session state; user uses the user's (the app may then change them)."},
             "gui": {"type": "boolean", "default": False, "description": "command is a graphical app: run it on the private screen itself (no terminal). Browsers need their own profile: [\"google-chrome\", \"--user-data-dir=/tmp/p\", \"--no-first-run\", \"--disable-gpu\", URL]; the snap Firefox cannot see /tmp, so give it a profile under home: [\"firefox\", \"--no-remote\", \"--profile\", \"~/snap/firefox/common/sandbox-profile\", URL]."},
             "cwd": S, "width": {**I, "minimum": 320, "maximum": 3800, "default": 1600},
             "height": {**I, "minimum": 200, "maximum": 2400, "default": 1000},
             "font_size": {"type": "number", "minimum": 6, "maximum": 32, "default": 13},
             "startup_seconds": {"type": "number", "minimum": 0, "maximum": 30, "default": 4},
             "title": S, **SHOT})),
    "sandbox_screenshot": (t_screenshot, "Screenshot the sandbox window (real pixels). Optional region crop and scale; "
        "include_text adds the screen as numbered text rows for exact reading.",
        obj({**ID, "region": obj({"x": I, "y": I, "width": I, "height": I}), "scale": {"type": "number", "minimum": 0.1, "maximum": 4},
             "include_text": SHOT["include_text"], "max_side": SHOT["max_side"]})),
    "sandbox_text": (t_text, "Read the sandbox screen as text, one numbered row per terminal line (no image). ansi=true keeps colors/styles as escape codes.",
        obj({**ID, "ansi": {"type": "boolean"}, "start_row": I, "end_row": I})),
    "sandbox_click": (t_click, "Click at screenshot pixel x/y or terminal cell row/column, then return a screenshot of the result.",
        obj({**ID, **TARGET, "button": {"enum": ["left", "middle", "right"], "default": "left"},
             "count": {**I, "minimum": 1, "maximum": 3, "default": 1}, **SHOT})),
    "sandbox_hover": (t_move, "Move the pointer to x/y or row/column without clicking (reveals hover states).",
        obj({**ID, **TARGET, **SHOT})),
    "sandbox_scroll": (t_scroll, "Scroll the mouse wheel at a point (default: window center).",
        obj({**ID, **TARGET, "direction": {"enum": ["up", "down", "left", "right"], "default": "down"},
             "amount": {**I, "minimum": 1, "maximum": 50, "default": 3}, **SHOT})),
    "sandbox_type": (t_type, "Type text into the focused field exactly (any language; in gui mode non-ASCII text is pasted "
        "through the sandbox's own clipboard). Click the field first in gui mode. submit=true presses Enter afterwards.",
        obj({**ID, "text": S, "submit": {"type": "boolean", "default": False},
             "method": {"enum": ["keys", "paste"], "description": "gui only: force key events or paste"}, **SHOT}, ["text"])),
    "sandbox_key": (t_key, "Press keys or chords in order, e.g. \"ctrl+p\" or [\"Escape\", \"down\", \"enter\"].",
        obj({**ID, "keys": {"oneOf": [S, {"type": "array", "items": S, "minItems": 1, "maxItems": 20}]}, **SHOT}, ["keys"])),
    "sandbox_resize": (t_resize, "Resize the sandbox window to test narrow/wide layouts.",
        obj({**ID, "width": I, "height": I, **SHOT}, ["width", "height"])),
    "sandbox_clipboard": (t_clipboard, "Put text or a PNG/JPEG image on the sandbox's own clipboard (for paste tests). Never touches the user's clipboard.",
        obj({**ID, "text": S, "image_path": S})),
    "sandbox_wait": (t_wait, "Wait until text appears (text) or disappears (absent) on a terminal screen, a window with this "
        "title appears (window_title, gui), or the screen settles (none given); then screenshot.",
        obj({**ID, "text": S, "absent": S, "window_title": S, "timeout_seconds": {"type": "number", "minimum": 0.5, "maximum": 120, "default": 15},
             "quiet_ms": {**I, "minimum": 100, "maximum": 10000}, **SHOT})),
    "sandbox_list": (t_list, "List open sandboxes.", obj({})),
    "sandbox_close": (t_close, "Close a sandbox (or \"all\") and stop its app and private screen.", obj({**ID})),
    "desktop_windows": (t_windows, "List the user's real desktop windows (id, title, class, size). Read-only.",
        obj({"query": {**S, "description": "Optional title/class substring"}})),
    "window_capture": (t_window_capture, "Screenshot one real desktop window by window_id or title/class query, read "
        "from its own buffer: the window is never raised, focused, or moved, and other windows covering it do not matter.",
        obj({"window_id": S, "query": S, "max_side": I})),
}


def reaper():
    while True:
        time.sleep(30)
        with LOCK:
            for sid, box in list(SANDBOXES.items()):
                if not box.alive() or time.time() - box.touched > IDLE_SECONDS:
                    SANDBOXES.pop(sid).close()


def result_error(err):
    body = {"error": err.code, "message": err.message}
    content = []
    if isinstance(err.hint, list):
        content = err.hint
    elif err.hint:
        body["detail"] = err.hint
    return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}] + content, "isError": True}


def main():
    out_lock = threading.Lock()

    def emit(msg):
        with out_lock:
            sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def shutdown(*_):
        for box in list(SANDBOXES.values()):
            box.close()
        os._exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        sweep_orphans()
    except Exception as err:  # a failed sweep must not stop the server
        print(f"visual-sandbox: orphan sweep failed: {err}", file=sys.stderr, flush=True)
    threading.Thread(target=reaper, daemon=True).start()

    def handle(req):
        rid, method = req.get("id"), req.get("method")
        if method == "initialize":
            params = req.get("params") or {}
            return emit({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "visual-sandbox", "version": VERSION},
                "instructions": "See and operate terminal UIs (by default your own OpenCode TUI) on a private invisible "
                                "screen: sandbox_open, then click/type/key/scroll; each action returns a screenshot. "
                                "Use window_capture to look at one real desktop window without disturbing the user."}})
        if method == "ping":
            return emit({"jsonrpc": "2.0", "id": rid, "result": {}})
        if method == "tools/list":
            tools = [{"name": n, "description": d, "inputSchema": s,
                      "annotations": {"readOnlyHint": n in ("sandbox_screenshot", "sandbox_text", "sandbox_list", "desktop_windows", "window_capture"),
                                      "openWorldHint": False}} for n, (_, d, s) in TOOLS.items()]
            return emit({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
        if method == "tools/call":
            params = req.get("params") or {}
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in TOOLS:
                return emit({"jsonrpc": "2.0", "id": rid, "result": result_error(ToolError(
                    "UNKNOWN_TOOL", f"unknown tool {name}; available: {', '.join(TOOLS)}"))})
            allowed = set(TOOLS[name][2]["properties"])
            extra = sorted(set(args) - allowed)
            if extra:
                return emit({"jsonrpc": "2.0", "id": rid, "result": result_error(ToolError(
                    "INVALID_ARGUMENT", f"{name} does not take {', '.join(extra)}; it takes: {', '.join(sorted(allowed)) or 'no arguments'}"))})
            try:
                content = TOOLS[name][0](args)
                return emit({"jsonrpc": "2.0", "id": rid, "result": {"content": content, "isError": False}})
            except ToolError as err:
                return emit({"jsonrpc": "2.0", "id": rid, "result": result_error(err)})
            except subprocess.TimeoutExpired as err:
                return emit({"jsonrpc": "2.0", "id": rid, "result": result_error(ToolError("TIMEOUT", f"{err.cmd[0]} timed out"))})
            except Exception as err:  # report, never crash the server
                return emit({"jsonrpc": "2.0", "id": rid, "result": result_error(ToolError("INTERNAL", f"{type(err).__name__}: {err}"))})
        if rid is not None:
            emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("method") == "tools/call":
            threading.Thread(target=handle, args=(req,), daemon=True).start()
        else:
            handle(req)
    shutdown()


if __name__ == "__main__":
    main()
