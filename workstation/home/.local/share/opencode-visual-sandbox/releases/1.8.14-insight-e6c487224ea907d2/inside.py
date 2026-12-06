#!/usr/bin/python3
"""What a program on a private screen opens stays on that screen.

A sandboxed app that opens a link, a file or a video hands it to the desktop's default program (xdg-open, gio open,
GLib's launch of a desktop entry, $BROWSER). With the user's own settings that program is the user's browser, and a
browser that already runs takes the link over its profile's socket and shows it in the user's window, with the
user's sound (2026-11-10: a video card clicked in a sandboxed WeChat played in the user's Chrome).

The sandbox server points GIO_LAUNCH_DESKTOP and BROWSER at this file. It decides, for the program that was asked
for, how it starts so that its window and sound stay inside the sandbox:

    chromium family     own profile under the sandbox root (the profile is what a running copy is found by)
    firefox, office,    the same, with each family's own switch
    VS Code family
    any other program   as it is (it inherits the sandbox's screen, bus and sound), unless a copy of it already
                        runs outside this sandbox: that copy could take the file, so a web page goes to a private
                        browser instead and anything else is not opened
    terminal sandbox    nothing is started (it has no desktop); the request is only written down

Every request is one line in <root>/opened.jsonl, which the server reports with the next screenshot.
Run as: inside.py <sandbox root> [--browser] -- <program or URL> [arguments]
"""
import json, os, shutil, sys, time

CHROMIUM = ("google-chrome", "chromium", "chrome", "microsoft-edge", "brave", "vivaldi", "opera", "thorium")
FIREFOX = ("firefox", "librewolf", "waterfox")
OFFICE = ("soffice", "libreoffice", "localc", "lowriter", "loimpress", "lodraw")
CODE = ("code", "code-insiders", "codium", "vscodium")
# Browsers a web page is shown in when the program asked for cannot be started inside, first one installed.
BROWSERS = ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "microsoft-edge-stable",
            "brave-browser", "vivaldi-stable")
# Programs that start a process of their own for every file, or find a running copy only over the session bus
# (which is the sandbox's own when the bus is private): a copy on the user's desktop never takes their file.
SEPARATE = {"mpv", "ffplay", "feh", "vlc"}
SEPARATE_ON_PRIVATE_BUS = {"celluloid", "totem", "eog", "loupe", "evince", "papers", "gedit", "gnome-text-editor"}
# A launcher in front of the real program says nothing about which program runs.
LAUNCHERS = {"sh", "bash", "dash", "zsh", "env", "python", "python3", "perl", "java", "node", "electron", "wine",
             "flatpak", "snap", "gtk-launch", "dbus-launch", "systemd-run"}
WEB = ("http://", "https://", "about:", "data:text/html")
PAGES = (".html", ".htm", ".xhtml", ".mhtml")
CHROMIUM_FLAGS = ("--no-first-run", "--no-default-browser-check", "--password-store=basic", "--disable-gpu",
                  "--autoplay-policy=no-user-gesture-required", "--new-window", "--start-maximized")
LOG = "opened.jsonl"
CONFIG = "inside.json"


def name_of(program):
    return os.path.basename(program.rstrip("/"))


def resolve(program):
    """The file a program name runs, links followed; the name itself when it is not found."""
    path = program if os.sep in program else shutil.which(program)
    return os.path.realpath(path) if path else program


def family(program):
    """chromium, firefox, office or code: how a program is given a profile of its own; None for any other."""
    for name in (name_of(program), name_of(resolve(program))):
        low = name.lower()
        if low in CODE:
            return "code"
        if low in OFFICE or low.startswith("libreoffice"):
            return "office"
        if any(low == k or low.startswith(k + "-") for k in FIREFOX):
            return "firefox"
        if any(low == k or low.startswith(k + "-") for k in CHROMIUM):
            return "chromium"
    return None


def is_snap(program):
    """Whether a program is a snap or a wrapper script that runs one: it cannot start under a private session."""
    real = resolve(program)
    if real.startswith("/snap/") or real == "/usr/bin/snap":
        return True
    try:
        with open(real, "rb") as f:
            head = f.read(2048)
    except OSError:
        return False
    return head.startswith(b"#!") and b"/snap/bin/" in head


def command_of(argv):
    """The command without a leading `env NAME=value ...`."""
    if argv and name_of(argv[0]) == "env":
        rest = [a for a in argv[1:]]
        while rest and ("=" in rest[0] and not rest[0].startswith("-")):
            rest.pop(0)
        if rest and not rest[0].startswith("-"):
            return rest
    return argv


def targets(arguments):
    """What is to be shown: the arguments that are not switches."""
    return [a for a in arguments if a and not a.startswith("-")]


def is_web(target):
    low = target.lower()
    if low.startswith(WEB):
        return True
    return low.split("?", 1)[0].split("#", 1)[0].endswith(PAGES)


def environment(pid, proc="/proc"):
    try:
        with open(os.path.join(proc, str(pid), "environ"), "rb") as f:
            rows = f.read().split(b"\0")
    except OSError:
        return None
    return dict(row.decode("utf-8", "replace").split("=", 1) for row in rows if b"=" in row)


def outside(program, display, proc="/proc"):
    """The pid of a copy of the program that runs on another screen than this sandbox's, or None.

    A copy is a process whose executable or first arguments name the program (/usr/share/code/code for `code`,
    `python3 /usr/bin/app` for a script). A heuristic by name: it errs towards finding one."""
    names = {name_of(program), name_of(resolve(program))} - LAUNCHERS - {""}
    if not names:
        return None
    real = resolve(program)
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return None
    for pid in pids:
        if int(pid) == os.getpid():
            continue
        try:
            exe = os.readlink(os.path.join(proc, pid, "exe")).removesuffix(" (deleted)")
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                words = [w.decode("utf-8", "replace") for w in f.read().split(b"\0")[:3] if w]
        except OSError:
            continue
        named = [exe] + words
        if not any(w == real or names & set(w.split("/")) for w in named if w.startswith("/")) \
                and not (words and name_of(words[0]) in names):
            continue
        env = environment(pid, proc)
        if env is None or not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
            continue        # no screen of its own: a helper, not a window that could take the file
        if env.get("DISPLAY") != display:
            return int(pid)
    return None


def private_browser(config):
    """A browser that can be given a profile of its own, or None."""
    for name in ([config["browser"]] if config.get("browser") else []) + list(BROWSERS):
        path = name if os.sep in name else shutil.which(name)
        if path and os.access(path, os.X_OK) and not is_snap(path):
            return path
    return None


def profile(root, name):
    path = os.path.join(root, "browser", name)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def with_profile(argv, kind, root, config):
    """The command with a profile of its own under the sandbox root."""
    program, rest = argv[0], list(argv[1:])
    if kind == "chromium":
        flags = [] if any(a.startswith("--user-data-dir") for a in rest) else \
            ["--user-data-dir=" + profile(root, "chrome")]
        flags += [f for f in CHROMIUM_FLAGS + tuple(config.get("browser_flags") or ()) if f not in rest]
        return [program] + flags + rest
    if kind == "firefox":
        if "--profile" in rest or "-profile" in rest:
            return argv
        return [program, "--new-instance", "--profile", profile(root, "firefox")] + rest
    if kind == "office":
        if any(a.startswith("-env:UserInstallation=") for a in rest):
            return argv
        return [program, "-env:UserInstallation=file://" + profile(root, "office")] + rest
    if kind == "code":
        if any(a.startswith("--user-data-dir") for a in rest):
            return argv
        return [program, "--user-data-dir", profile(root, "code"), "--disable-gpu", "--new-window"] + rest
    return argv


def decide(argv, config, root, environ=None, browser=False, proc="/proc"):
    """What to start for a request, and the line that records it: (command or None, record).

    argv is the program and its arguments as the desktop entry gave them; with browser=True it is only what is
    to be shown ($BROWSER <url>)."""
    environ = os.environ if environ is None else environ
    display = environ.get("DISPLAY", "")
    argv = list(argv) if browser else command_of(list(argv))
    asked = None if browser else name_of(argv[0])
    shown = targets(argv if browser else argv[1:])
    record = {"at": round(time.time(), 3), "id": os.getpid(), "targets": shown[:8], "asked": asked or "browser"}

    def no(reason, **more):
        return None, dict(record, opened=False, reason=reason, **more)

    def yes(command, how, **more):
        return command, dict(record, opened=True, program=name_of(command[0]), how=how, **more)

    def page(reason):
        """A web page the asked-for program cannot show inside goes to a browser with a private profile."""
        path = private_browser(config)
        if path is None or not shown or not all(is_web(t) for t in shown):
            return no(reason)
        return yes(with_profile([path] + shown, "chromium", root, config), "private_profile", instead_of=asked, because=reason)

    if config.get("mode") != "gui":
        return no("terminal")
    if browser:
        path = private_browser(config)
        if path is None:
            return no("no_browser")
        return yes(with_profile([path] + argv, "chromium", root, config), "private_profile")
    kind = family(argv[0])
    if is_snap(argv[0]):
        return page("snap")
    if kind is not None:
        if kind == config.get("app_family") and config.get("profile") == "user":
            # the sandboxed app is this program with the user's own profile: a second copy would take it over
            return yes(argv, "as_is")
        return yes(with_profile(argv, kind, root, config), "private_profile")
    separate = SEPARATE | (SEPARATE_ON_PRIVATE_BUS if config.get("bus", "private") == "private" else set())
    if {name_of(argv[0]), name_of(resolve(argv[0]))} & separate:
        return yes(argv, "as_is")
    pid = outside(argv[0], display, proc)
    if pid is not None:
        return page("runs_outside")
    return yes(argv, "as_is")


def write(root, record):
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode()
    fd = os.open(os.path.join(root, LOG), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def read(root, offset=0):
    """The complete lines written since offset: (records, new offset). A later line with the same id replaces
    the earlier one (a start that failed after it was written down)."""
    try:
        with open(os.path.join(root, LOG), "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    rows = {}
    for line in data[:end].splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows[(row.get("id"), tuple(row.get("targets") or ()))] = row
    return list(rows.values()), offset + end


def main(arguments):
    if len(arguments) < 3 or "--" not in arguments[1:]:
        print("usage: inside.py <sandbox root> [--browser] -- <program or URL> [arguments]", file=sys.stderr)
        return 2
    root, cut = arguments[0], arguments.index("--", 1)
    browser, argv = "--browser" in arguments[1:cut], arguments[cut + 1:]
    if not argv:
        return 2
    try:
        with open(os.path.join(root, CONFIG)) as f:
            config = json.load(f)
    except (OSError, ValueError):
        config = {}         # no sandbox to stay inside: nothing is started
    command, record = decide(argv, config, root, browser=browser)
    try:
        write(root, record)
    except OSError:
        pass
    if command is None:
        return 0
    # GLib's own helper marks the process as the launched one and connects its output to the journal.
    helper = config.get("launcher")
    os.environ["GIO_LAUNCHED_DESKTOP_FILE_PID"] = str(os.getpid())
    try:
        if helper and os.access(helper, os.X_OK) and not browser:
            os.execv(helper, [helper] + command)
        os.execvp(command[0], command)
    except OSError as err:
        try:
            write(root, dict(record, opened=False, reason="failed", detail=str(err)[:200]))
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
