#!/usr/bin/env python3
"""What the user opens in OpenCode's side panel and closes again: a page of the agent's Chrome, a program of this
computer (2026-11-24, the user: 「也能打开浏览器和输入或者打开电脑上的任意软件 … 侧栏能多开，用户能自己关闭和随意开启新的」).
Both are cards like every window of the agent screen, held by the user from the start. Closing a tab closes what the
user opened and nothing an agent opened.

  a page     a new window of the Chrome the agents use, with its profile (who is signed in there is signed in here). It
             is started the way the browser agent starts it: its own launcher (spawn_chrome of the release OpenCode is
             set to use), which keeps its checks (the private sound, one owner of the profile) and also starts Chrome
             when none runs. The window is recognised by the startup id it was asked for with, not by guessing which
             of the new windows it is. It has no lease: no agent's tool knows it until the user hands it over.
  a program  on a screen of its own (card_host.py: Xephyr, as large as the panel shows it, its own window manager and
             message bus), with the user's own settings and data. One that runs already is not started twice.
"""
import configparser
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import nested  # noqa: E402
import stage  # noqa: E402
from agent_screens import atoms_of, fill, open_display, read_windows, run  # noqa: E402
from cards import (PANEL, STARTUP, Refused, alive, make_card_dir, new_id, root_dir, tag_window,  # noqa: E402
                   update_card)
from control_bar import control_record, read_json, write_json  # noqa: E402

PAGE_WAIT = 25.0                 # a page's window may take this long to come (a Chrome that has to start first)
PROGRAM_WAIT = 20.0              # ...and a program's
CLOSE_WAIT = 2.5                 # a window that is still there after this asks something before it closes
AGAIN = 60.0                     # closed once more this soon, a program that does not react is ended
SMALLEST, LARGEST = (320, 240), (4096, 4096)
RESIZE_WAIT = 1.2
SCHEMES = ("http", "https", "file")
ZOOMS = (25, 33, 50, 67, 75, 80, 90, 100, 110, 125, 150, 175, 200, 250, 300, 400, 500)
COMMON_DIRS = {"/usr/bin", "/bin", "/usr/local/bin", "/usr/games", "/usr/sbin", "/sbin", "/usr/libexec",
               "/usr/lib", "/usr/local/sbin", "/snap/bin"}
MEMORY = "8G"


def clean_url(value, schemes=SCHEMES):
    """An address to open: http, https or file; what has no scheme is https."""
    text = str(value or "").strip()
    if not text or len(text) > 8192 or any(ord(c) < 32 for c in text):
        raise Refused("BAD_URL", "这个网址打不开")
    if text == "about:blank":
        return text
    if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", text) or re.match(r"[\w.-]+:\d+(/|$)", text):
        local = re.match(r"(localhost|127\.|\[::1\])", text)
        text = ("http://" if local else "https://") + text
    try:
        parts = urlsplit(text)
    except ValueError:
        raise Refused("BAD_URL", "这个网址打不开") from None
    if parts.scheme.lower() not in schemes or (parts.scheme != "file" and not parts.hostname):
        raise Refused("BAD_URL", "只能打开 http、https 和本机文件的网址", scheme=parts.scheme)
    return text


def read_jsonc(path):
    """A JSON file with comments and trailing commas."""
    text = Path(path).read_text()
    out, at = [], 0
    for m in re.finditer(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', text, re.S):
        out.append(text[at:m.start()])
        out.append(m.group(0) if m.group(0)[0] == '"' else " ")
        at = m.end()
    out.append(text[at:])
    joined = "".join(out)
    return json.loads(re.sub(r'("(?:\\.|[^"\\])*")|,(\s*[}\]])', lambda m: m.group(1) or m.group(2), joined))


def browser_settings():
    """How the agents' Chrome is started: {"server": the browser agent's program, "environment": its settings}, as
    OpenCode starts it now; a file named by OPENCODE_AGENT_WEB may say so instead, or name a plain command."""
    path = os.environ.get("OPENCODE_AGENT_WEB")
    try:
        if path:
            value = json.loads(Path(path).read_text())
        else:
            config = Path(os.environ.get("OPENCODE_CONFIG_DIR") or Path.home() / ".config/opencode")
            entry = next(e for name in ("opencode.jsonc", "opencode.json") if (config / name).is_file()
                         for e in [web_entry(read_jsonc(config / name))] if e)
            value = {"server": next(a for a in entry["command"] if str(a).endswith("/server.py")),
                     "environment": {k: v for k, v in (entry.get("environment") or {}).items() if isinstance(v, str)}}
    except (OSError, ValueError, StopIteration, KeyError, TypeError):
        raise Refused("NO_BROWSER", "这台机器上没有配置 Agent 用的浏览器") from None
    if not isinstance(value, dict) or not (value.get("server") or value.get("command")):
        raise Refused("NO_BROWSER", "这台机器上没有配置 Agent 用的浏览器")
    return value


def web_entry(config):
    """The browser agent among a configuration's MCP servers: the one that runs its server.py and names a Chrome."""
    servers = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
    servers = servers.get("servers") if isinstance(servers.get("servers"), dict) else servers
    for name in ("web", *servers):
        entry = servers.get(name)
        if isinstance(entry, dict) and "opencode-browser-agent" in json.dumps(entry.get("command") or []) and \
                "BROWSER_AGENT_PROFILE_DIR" in (entry.get("environment") or {}):
            return entry
    return None


# ---- programs ----------------------------------------------------------------------------------------------------
def desktop_entry(desktop_id):
    """An installed program by its desktop id ("org.gnome.Calculator.desktop"): its name and its command. Read as the
    desktop reads it, never run by a shell."""
    if not isinstance(desktop_id, str) or not re.fullmatch(r"[\w.@+-]+?(\.desktop)?", desktop_id):
        raise Refused("NO_APP", "没有这个程序", app=str(desktop_id)[:80])
    name = desktop_id if desktop_id.endswith(".desktop") else desktop_id + ".desktop"
    home = Path.home()
    roots = [os.environ.get("XDG_DATA_HOME") or str(home / ".local/share"),
             *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"),
             "/usr/local/share", "/usr/share", str(home / ".local/share/flatpak/exports/share"),
             "/var/lib/flatpak/exports/share", "/var/lib/snapd/desktop"]
    path = next((p for root in roots for p in [Path(root) / "applications" / name] if p.is_file()), None)
    if path is None:
        raise Refused("NO_APP", "没有这个程序", app=name)
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    cfg.optionxform = str
    try:
        cfg.read(path)
        entry = cfg["Desktop Entry"]
    except (configparser.Error, KeyError, UnicodeDecodeError):
        raise Refused("NO_APP", "这个程序的启动文件读不懂", app=name) from None
    if entry.get("Type") != "Application" or entry.get("Hidden", "false").lower() == "true":
        raise Refused("NO_APP", "没有这个程序", app=name)
    if entry.get("Terminal", "false").lower() == "true":
        raise Refused("TERMINAL_APP", "这是终端里的程序，请在终端里打开", app=name, command=entry.get("Exec", ""))
    lang = (os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or "").split(".")[0]
    title = entry.get(f"Name[{lang}]") or entry.get(f"Name[{lang.split('_')[0]}]") or entry.get("Name") or name
    return {"id": name, "name": title, "exec": entry.get("Exec", ""), "wmclass": entry.get("StartupWMClass", ""),
            "path": str(path)}


def command_of(exec_line, files=()):
    """The words of a desktop entry's command, with the files to open at its %f, %F, %u or %U (at its end when it
    names none)."""
    words, placed = [], False
    try:
        tokens = shlex.split(exec_line)
    except ValueError:
        raise Refused("NO_APP", "这个程序的启动命令读不懂") from None
    for token in tokens:
        if token in ("%f", "%u", "%F", "%U"):
            words += list(files)[:1] if token in ("%f", "%u") else list(files)
            placed = True
        elif token in ("%i", "%c", "%k"):
            continue
        else:
            words.append(re.sub(r"%(.)", lambda m: "%" if m.group(1) == "%" else "", token))
    return words if placed else words + list(files)


def is_snap(program):
    """Whether a program is a snap or a script that runs one: a snap asks the user's own message bus for its
    confinement and cannot start on a private one."""
    path = shutil.which(program) or program
    real = os.path.realpath(path)
    if real.startswith("/snap/") or real == "/usr/bin/snap":
        return True
    try:
        head = Path(real).open("rb").read(2048)
        return head.startswith(b"#!") and b"/snap/bin/" in head
    except OSError:
        return False


INTERPRETER = re.compile(r"(?:ba|da|z|fi|k)?sh|env|python[\d.]*|perl[\d.]*|ruby[\d.]*|node|nodejs|bun|deno|java|"
                         r"gjs(?:-console)?|php[\d.]*|lua[\d.]*|wish[\d.]*|busctl|flatpak")


def program_of(argv):
    """A command without `env` and what it sets: the program and what it is given."""
    words = list(argv)
    if os.path.basename(words[0]) == "env":
        words = words[1:]
        while words and (words[0].startswith("-") or "=" in words[0]):
            words = words[1:]
    return words or list(argv)


def script_of(argv):
    """The script a command runs, when it is one (its file begins with #!) or an interpreter is given one; else None."""
    real = os.path.realpath(shutil.which(argv[0]) or argv[0])
    if INTERPRETER.fullmatch(os.path.basename(real)):
        return next((os.path.realpath(word) for word in argv[1:] if not word.startswith("-") and os.path.isfile(word)), None)
    try:
        with open(real, "rb") as f:
            return real if f.read(2) == b"#!" else None
    except OSError:
        return None


def running(argv, names=()):
    """The processes of this user that are this program: the same file, a program of the same name, one out of the same
    directory of its own (/opt/google/chrome, /usr/lib/libreoffice/program: a script starts another file there), or an
    interpreter at the same script. Of an interpreter nothing is known but its script."""
    argv = program_of(argv)
    real, script = os.path.realpath(shutil.which(argv[0]) or argv[0]), script_of(argv)
    names = {os.path.basename(argv[0]).lower(), os.path.basename(real).lower(), *(n.lower() for n in names if n)}
    names = {name for name in names if not INTERPRETER.fullmatch(name)}
    folder = os.path.dirname(real)
    folder = folder if folder not in COMMON_DIRS and not folder.startswith(str(Path.home() / ".local/bin")) \
        and not INTERPRETER.fullmatch(os.path.basename(real)) else None
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            exe = os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)")
            words = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")[:8] if script else ()
        except OSError:
            continue
        if os.path.basename(exe).lower() in names or (folder and exe.startswith(folder + "/")) or \
                (script and INTERPRETER.fullmatch(os.path.basename(exe)) and
                 any(word.startswith("/") and os.path.realpath(word) == script for word in words)):
            found.append(int(pid))
    return found


class Launch:
    """A page's window on its way: called now and then, it raises the launcher's own reason when it failed."""

    def __init__(self, proc, tells):
        self.proc, self.tells = proc, tells

    def __call__(self):
        if self.proc.poll() is None or not self.tells or self.proc.stdout.closed:
            return
        told = self.proc.stdout.read(1 << 16)
        self.proc.stdout.close()
        try:
            answer = json.loads(told)
        except ValueError:
            answer = {}
        if not answer.get("ok"):
            raise Refused("BROWSER_FAILED", "Agent 用的浏览器打不开页面",
                          reason=str(answer.get("error") or f"exit {self.proc.returncode}")[:300])

    def end(self):
        """It is not waited for any more (the Chrome it started, if it got that far, is not its)."""
        try:
            self.proc.terminate()
            if self.tells and not self.proc.stdout.closed:
                self.proc.stdout.close()
        except OSError:
            pass


class Opener:
    """Opens and closes the user's cards, and does what their tabs ask of them."""

    def __init__(self, deck, inputs, display_name, auth):
        self.deck, self.inputs, self.display_name, self.auth = deck, inputs, display_name, auth
        self.scoped = None
        self.unanswered = {}             # card id -> when its program did not react to being closed

    # ---- the outer screen, looked at now ---------------------------------------------------------------------------
    def windows(self):
        d, atoms = open_display(self.display_name, self.auth)
        try:
            return read_windows(d, atoms)
        finally:
            d.close()

    def await_window(self, match, seconds, meanwhile=None):
        deadline, kept = time.monotonic() + seconds, {}
        d, atoms = open_display(self.display_name, self.auth)
        try:
            while True:
                for wid, win in read_windows(d, atoms, kept).items():
                    if match(win):
                        return wid, win
                if meanwhile is not None:
                    meanwhile()
                if time.monotonic() > deadline:
                    return None, None
                time.sleep(0.06)
        finally:
            d.close()

    def tag(self, wid, ident, directory):
        d, _ = open_display(self.display_name, self.auth)
        try:
            tag_window(d, wid, ident, directory)
            d.sync()
        finally:
            d.close()

    def size_asked(self, request):
        try:
            size = request.get("size") or [request["width"], request["height"]]
            return clamp_size(int(size[0]), int(size[1]))
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return None

    # ---- a page ----------------------------------------------------------------------------------------------------
    def open_web(self, request):
        url = clean_url(request.get("url") or "about:blank")
        settings = browser_settings()
        ident = new_id()
        startup = f"{STARTUP}{ident}_TIME{int(time.time() * 1000) & 0x7FFFFFFF}"
        size = self.size_asked(request)
        host = urlsplit(url).hostname or ("本机文件" if url.startswith("file:") else "新页面")
        info = {"kind": "web", "url": url, "title": f"Chrome · {host}",
                **({"session": request["session"]} if isinstance(request.get("session"), str) else {})}
        directory = make_card_dir(ident, info)
        if size:
            write_json(directory / "view.json", view_size(size))
        launch = None
        try:
            launch = self.launch_browser(settings, url, startup)
            wid, _ = self.await_window(lambda w: ident in (w.startup or ""), PAGE_WAIT, launch)
        except BaseException:
            if launch is not None:
                launch.end()
            shutil.rmtree(directory, ignore_errors=True)
            raise
        if wid is None:
            # Nobody waits for it any more. Should it come all the same (Chrome had been started by then), it is the user's:
            # the Deck knows it by its startup id, and what it was opened for is still in its directory.
            launch.end()
            raise Refused("NO_WINDOW", "Chrome 没有打开这个页面的窗口")
        self.tag(wid, ident, directory)
        update_card(directory, shown=time.time(), xid=wid)
        return {"ok": True, "card": self.settled(ident, wid, size)}

    def launch_browser(self, settings, url, startup):
        """Start the new window; returns what watches the start (Launch)."""
        env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "TMPDIR",
                                          "DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_DATA_DIRS") if k in os.environ}
        env.update(DISPLAY=self.display_name, **({"XAUTHORITY": self.auth} if self.auth else {}))
        env.update({k: v for k, v in (settings.get("environment") or {}).items() if isinstance(v, str)})
        if settings.get("command"):
            argv = [*map(str, settings["command"]), "--new-window", "--", url]
            env.update(DESKTOP_STARTUP_ID=startup)
            task = None
        else:
            argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("card_web.py"))]
            task = json.dumps({"server": settings["server"], "url": url, "startup": startup})
        try:
            proc = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE if task else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if task else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            if task:
                proc.stdin.write(task.encode())
                proc.stdin.close()
        except OSError as error:
            raise Refused("BROWSER_FAILED", "Agent 用的浏览器启动不了", reason=str(error)[:200]) from None

        return Launch(proc, bool(task))

    def settled(self, ident, wid, size):
        """The new card as the list has it, once it has the size it was opened with (the tiler's first look at it may
        have been before it was known as the user's)."""
        deadline, asked, card = time.monotonic() + 2.0, 0.0, None
        while time.monotonic() < deadline:
            try:
                card = self.deck.fresh(ident, 0.2)
            except Refused:
                time.sleep(0.03)
                continue
            if size is None or tuple(card.size) == tuple(size):
                break
            if time.monotonic() - asked > 0.4:
                asked = time.monotonic()
                self.ask_size(wid, size, card)
            time.sleep(0.03)
        return card.public() if card is not None else {"id": ident}

    # ---- a program ---------------------------------------------------------------------------------------------------
    def open_app(self, request):
        files = [str(f) for f in request.get("files") or () if isinstance(f, str)][:50]
        argv = request.get("argv")
        if request.get("desktop_id"):
            entry = desktop_entry(request["desktop_id"])
            argv = command_of(entry["exec"], files)
            app, name, names = entry["id"], entry["name"], (entry["wmclass"], entry["id"].removesuffix(".desktop"))
        elif isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv):
            argv, app, names = [*argv, *files], None, ()
            name = os.path.basename(argv[0])
        else:
            raise Refused("BAD_REQUEST", "没有说打开哪个程序（desktop_id 或 argv）")
        if not argv or not shutil.which(argv[0]):
            raise Refused("NO_APP", "这个程序没有安装", app=app or (argv or [""])[0])
        if is_snap(program_of(argv)[0]):
            raise Refused("SNAP_APP", "这个程序是 snap，不能在单独的屏幕里打开", app=app or argv[0])
        busy = running(argv, names)
        if busy and request.get("again") is not True:
            raise Refused("RUNNING", f"{name} 已经开着了，同一个程序不能同时开两份", app=app or argv[0], pids=busy[:5])
        title = str(request.get("title") or name)[:80]
        size = self.size_asked(request) or (1200, 900)
        ident = new_id()
        directory = make_card_dir(ident, {
            "kind": "app", "title": title, "program": name, "argv0": os.path.basename(argv[0]), **({"app": app} if app else {}),
            **({"session": request["session"]} if isinstance(request.get("session"), str) else {})})
        write_json(directory / "view.json", view_size(size))
        self.host(ident, directory, title, size, argv, request)

        def failed():
            end = read_json(directory / "app-exit.json") or {}
            if end and not end.get("shown"):
                raise Refused("APP_EXITED", f"{title} 没有开起来就退出了", exit=end.get("code"), log=tail(directory / "app.log"))
            host = read_json(directory / "host.json")
            if host and not alive(host.get("pid"), host.get("start")):
                raise Refused("APP_FAILED", f"{title} 的屏幕没有开起来", log=tail(directory / "host.log"))
        try:
            wid, _ = self.await_window(lambda w: w.title.endswith(f" · {ident}"), PROGRAM_WAIT, failed)
            if wid is None:
                raise Refused("APP_FAILED", f"{title} 的屏幕没有开起来", log=tail(directory / "host.log"))
            self.tag(wid, ident, directory)
            update_card(directory, shown=time.time(), xid=wid)
            deadline = time.monotonic() + PROGRAM_WAIT
            while not (read_json(directory / "host.json") or {}).get("windows"):
                failed()
                if time.monotonic() > deadline:
                    break                       # it takes its time: the tab shows its screen meanwhile
                time.sleep(0.1)
        except BaseException:
            self.deck.ending.add(ident)         # nothing of it is left over, not even for a moment in the list
            try:
                self.end_host(directory)
                self.await_gone(ident, lambda w: w.title.endswith(f" · {ident}"), 3.0)
                shutil.rmtree(directory, ignore_errors=True)
            finally:
                self.deck.ending.discard(ident)
            raise
        return {"ok": True, "card": self.settled(ident, wid, size)}

    def await_gone(self, ident, match, seconds):
        """Wait until a window is gone, from the screen and from the list."""
        deadline = time.monotonic() + seconds
        while any(match(w) for w in self.windows().values()) and time.monotonic() < deadline:
            time.sleep(0.05)
        while ident in self.deck.cards and time.monotonic() < deadline:
            self.deck.dirty = True
            self.deck.poke()
            time.sleep(0.02)

    def host(self, ident, directory, title, size, argv, request):
        """The program on a screen of its own, in a scope of its own: it outlives this service."""
        scale = request.get("scale")
        settings = read_json(root_dir().with_name("screen.json")) or {}
        if not isinstance(scale, (int, float)) or not 0.5 <= scale <= 4:
            scale = (settings.get("scale") or 100) / 100
        sound = request.get("sound") if request.get("sound") in ("user", "none") else "private"
        cwd = request.get("cwd") if isinstance(request.get("cwd"), str) and os.path.isdir(request["cwd"]) else str(Path.home())
        line = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("card_host.py")), "--dir", str(directory),
                "--title", f"{title} · {ident}", "--host-display", self.display_name, "--host-xauthority", self.auth or "",
                "--width", str(size[0]), "--height", str(size[1]), "--scale", f"{scale:g}", "--sound", sound, "--cwd", cwd,
                "--", *argv]
        if self.scoped is None:
            state = run(["systemctl", "--user", "is-system-running"], dict(os.environ))
            self.scoped = bool(shutil.which("systemd-run")) and bool(state) and state.stdout.strip() in ("running", "degraded")
        if self.scoped:
            line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{ident}",
                    "-p", f"MemoryMax={MEMORY}", "-p", "TimeoutStopSec=10", "--", *line]
        try:
            log = open(directory / "host.log", "ab")
            subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            log.close()
        except OSError as error:
            shutil.rmtree(directory, ignore_errors=True)
            raise Refused("APP_FAILED", f"{title} 开不起来", reason=str(error)[:200]) from None

    def end_host(self, directory):
        """End a program's screen: its host stops the program and everything it started."""
        record = read_json(Path(directory) / "host.json") or {}
        if alive(record.get("pid"), record.get("start")):
            try:
                os.kill(record["pid"], signal.SIGTERM)
            except OSError:
                pass

    # ---- a card's size, and its end ----------------------------------------------------------------------------------
    def resize(self, request):
        """Give a window the user opened the size the panel shows it at, pixel for pixel."""
        card = self.mine(request, "大小")
        size = self.size_asked(request)
        if size is None:
            raise Refused("BAD_REQUEST", "没有说多大")
        got = self.resize_card(card, size, wait=RESIZE_WAIT)
        return {"ok": True, "size": list(got), "asked": list(size), "exact": tuple(got) == tuple(size)}

    def resize_card(self, card, size, wait=0.0):
        directory = Path(card.dir)
        before = read_json(directory / "view.json") or {}
        write_json(directory / "view.json", {**before, **view_size(size)})
        self.ask_size(card.wid, size, card)
        deadline, got = time.monotonic() + wait, card.size
        while time.monotonic() < deadline:
            got = self.deck.fresh(card.id, 0.1).size
            if tuple(got) == tuple(size):
                break
            time.sleep(0.03)
        return got

    def ask_size(self, wid, size, card=None):
        """Asked of the window manager at once, at the place the tiler gives it, so that it does not wait for its
        next pass."""
        from Xlib import X, protocol
        d, _ = open_display(self.display_name, self.auth)
        try:
            flags, x, y = 10 | 1 << 10 | 1 << 11 | 2 << 12, 0, 0
            if card is not None and card.room:
                x0, y0, x1, y1 = card.room
                x, y = fill(card.box[0], size[0], x0, x1 - x0), fill(card.box[1], size[1], y0, y1 - y0)
                flags |= 1 << 8 | 1 << 9
            message = protocol.event.ClientMessage(window=wid, client_type=d.intern_atom("_NET_MOVERESIZE_WINDOW"), data=(
                32, [flags, x & 0xFFFFFFFF, y & 0xFFFFFFFF, size[0], size[1]]))
            d.screen().root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            d.close()

    def mine(self, request, what):
        card = self.deck.find(request.get("card"))
        if card.owner != "user" or not card.dir or not PANEL.fullmatch(Path(card.dir).name):
            raise Refused("NOT_YOURS", f"这是 Agent 的窗口，{what}由 Agent 定" if what == "大小" else "这是 Agent 的窗口，不从这里关",
                          card=card.id, holder=card.holder)
        return card

    def close(self, request):
        """Close what the user opened. A program that asks something first (unsaved work) is left open and says so;
        `force` ends a program anyway."""
        card = self.mine(request, "关闭")
        directory = Path(card.dir)
        if card.kind == "app" and card.display:
            (directory / "closing").touch(mode=0o600)
            if request.get("force") is True:
                self.end_host(directory)
            else:
                try:
                    self.close_inside(card.display)
                except nested.Silent:
                    if time.monotonic() - self.unanswered.pop(card.id, -1e9) > AGAIN:
                        self.unanswered[card.id] = time.monotonic()
                        (directory / "closing").unlink(missing_ok=True)
                        raise Refused("NOT_RESPONDING", "这个程序没有反应，再关一次就结束它", card=card.id) from None
                    self.end_host(directory)
        else:
            stage.request("close", wid=card.wid, reason="closed in OpenCode's side panel")
            if not stage.state_path().exists():
                self.close_window(card.wid)
        deadline = time.monotonic() + CLOSE_WAIT
        while time.monotonic() < deadline:
            try:
                self.deck.fresh(card.id, 0.1)
            except Refused:
                self.clear(directory)
                return {"ok": True, "closed": True}
            time.sleep(0.05)
        return {"ok": True, "closed": False, "asks": True, "error": "它在关闭之前还要问你"}

    @staticmethod
    def clear(directory):
        """Closed: its directory goes at once, with its bar (which ends when it is gone)."""
        host = read_json(directory / "host.json") or {}
        deadline = time.monotonic() + 3.0
        while alive(host.get("pid"), host.get("start")) and time.monotonic() < deadline:
            time.sleep(0.05)
        shutil.rmtree(directory, ignore_errors=True)

    def close_window(self, wid):
        from Xlib import X, protocol
        d, _ = open_display(self.display_name, self.auth)
        try:
            message = protocol.event.ClientMessage(window=wid, client_type=d.intern_atom("_NET_CLOSE_WINDOW"),
                                                   data=(32, [X.CurrentTime, 2, 0, 0, 0]))
            d.screen().root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            d.close()

    @staticmethod
    def close_inside(display_name):
        """Every window of a program asked to close, as its own close button asks."""
        from Xlib import X, protocol
        try:
            d = nested.connect(display_name)
        except nested.Silent:
            raise
        except Exception:  # noqa: BLE001 - its screen is gone already
            return
        try:
            atoms, root = atoms_of(d), d.screen().root
            for wid in read_windows(d, atoms):
                message = protocol.event.ClientMessage(window=wid, client_type=atoms["_NET_CLOSE_WINDOW"],
                                                       data=(32, [X.CurrentTime, 2, 0, 0, 0]))
                root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            nested.close(d)

    # ---- what a page's tab asks -----------------------------------------------------------------------------------------
    def page(self, request, held):
        """navigate, back, forward, reload, stop, zoom: with the keys Chrome has for them. Nothing else reaches a page
        of this Chrome: its debugging port is off and BrowserSkill acts only on tabs of an agent's task."""
        card = self.deck.find(request.get("card"))
        if card.kind != "web":
            raise Refused("NOT_A_PAGE", "这个窗口不是网页", card=card.id)
        by = {"by": "agent"} if request.get("by") == "agent" else {}

        def key(name):
            self.inputs.keyboard({"op": "key", "card": card.id, "key": name, **by}, held)
        op = request["op"]
        if op == "navigate":
            url = clean_url(request.get("url"), SCHEMES if not by else ("http", "https"))
            key("ctrl+l")
            time.sleep(0.08)
            self.inputs.keyboard({"op": "text", "card": card.id, "text": url, **by}, held)
            time.sleep(0.05)
            key("Delete")                   # what Chrome completed of its own is selected behind it: not part of it
            key("Return")
            if card.dir:
                update_card(card.dir, url=url, asked=time.time())
            return {"ok": True, "url": url}
        if op == "zoom":
            return self.zoom(card, request, key)
        key({"back": "alt+Left", "forward": "alt+Right", "reload": "ctrl+r", "stop": "Escape"}[op])
        return {"ok": True}

    def zoom(self, card, request, key):
        """Chrome's own zoom of the page: a step in or out, 100%, or to a percentage of its ladder."""
        want = request.get("to")
        if want in ("in", "out", "reset"):
            key({"in": "ctrl+equal", "out": "ctrl+minus", "reset": "ctrl+0"}[want])
            return {"ok": True}
        try:
            percent = min(ZOOMS, key=lambda z: abs(z - int(want)))
        except (TypeError, ValueError):
            raise Refused("BAD_REQUEST", "缩放：in、out、reset 或百分比") from None
        key("ctrl+0")
        steps = ZOOMS.index(percent) - ZOOMS.index(100)
        for _ in range(abs(steps)):
            key("ctrl+equal" if steps > 0 else "ctrl+minus")
        return {"ok": True, "percent": percent}

    # ---- who holds a card -------------------------------------------------------------------------------------------------
    def control(self, request):
        """Take over, hand over, pause: the record the control bar's buttons write (by "human-panel"), with the note or
        reason and, when a card is handed over, the session whose agent gets it. What the user did while they had it
        goes with it (handover.json beside control.json)."""
        card = self.deck.find(request.get("card"))
        mode = request.get("mode")
        if mode not in ("human", "agent", "paused"):
            raise Refused("BAD_REQUEST", "只能交给你（human）、Agent（agent）或暂停（paused）")
        if not card.dir:
            raise Refused("NO_CONTROL", "这个窗口没有交接：谁都可以直接操作")
        state = read_json(Path(card.dir) / "control.json")
        by_agent = request.get("by") == "agent"
        if by_agent:
            mine = (state or {}).get("mode") == "human" and (state or {}).get("by") == "agent"
            if mode != "human" and not mine:
                raise Refused("USER_HOLDS", "只有用户能把它交给 Agent", holder=card.holder)
            if mode == "human" and (state or {}).get("mode") == "human":
                raise Refused("USER_HOLDS", "用户已经在操作它了", holder=card.holder)
        self.write_control(card, state, mode, "agent" if by_agent else "human-panel", request)
        stage.request("look")                          # the tiler puts the shield up or takes it off at once
        return {"ok": True, "card": self.deck.fresh(card.id).public()}

    def hand_over(self, request):
        """The user gives a window to the agent of a session: {"card", "session", "note"?}."""
        if not isinstance(request.get("session"), str) or not request["session"]:
            raise Refused("BAD_REQUEST", "没有说交给哪个会话的 Agent")
        return self.control({**request, "mode": "agent", "by": None})

    def take_over(self, request):
        """The user takes a window back from the agent: {"card", "reason"?}."""
        return self.control({**request, "mode": "human", "by": None})

    def take(self, card, how):
        """The user clicked into a window the agent holds and does not act in (card_input.py)."""
        self.write_control(card, read_json(Path(card.dir) / "control.json"), "human", "human-panel", {"how": how})

    def write_control(self, card, state, mode, by, request):
        path = Path(card.dir) / "control.json"
        text = {k: str(request[k])[:500] for k in ("note", "reason") if isinstance(request.get(k), str) and request[k].strip()}
        outcome = request.get("outcome") if request.get("outcome") in ("done", "declined") else "done" if mode == "agent" else None
        record = control_record(state, mode, text.get("note"), outcome)
        record["by"] = by
        if mode != "agent" and text.get("reason"):
            record["reason"] = text["reason"]
        if request.get("how"):
            record["how"] = request["how"]
        session = request.get("session") if isinstance(request.get("session"), str) else (state or {}).get("session")
        if session:
            record["session"] = session
        for key in ("agent",):
            if isinstance(request.get(key), str):
                record[key] = request[key][:120]
        now = {"url": card.url, "title": card.title}
        if mode == "human":
            record["taken_at"] = now                   # what is there when the user takes it, to tell what they changed
        elif mode == "agent" and by != "agent":
            if self.inputs.about is not None:          # where the page is it says itself, if it can
                now["url"] = self.inputs.about.address(card, 0.8) or now["url"]
            told = self.handover(card, state or {}, record, now)
            write_json(Path(card.dir) / "handover.json", told)
            record["handover"] = {"file": str(Path(card.dir) / "handover.json"), "actions": len(told["actions"]),
                                  **{k: v for k, v in now.items() if v}}
        # What whoever had it is sending into it just now ends here, and what they hold down comes up
        with self.inputs.changing(card, {"agent": "user", "human": "agent"}.get(mode)):
            write_json(path, record)

    def handover(self, card, state, record, now):
        """What the agent that gets a window is told: by whom, with which note, what is in it, what the user did in it
        while they held it and what they typed into ordinary fields (never into a password field)."""
        began = state.get("ts") if state.get("mode") == "human" and isinstance(state.get("ts"), (int, float)) else 0.0
        deeds = self.inputs.deeds_of(card, began)
        before = state.get("taken_at") if isinstance(state.get("taken_at"), dict) else None
        try:
            fields = self.inputs.about.typed_fields(card, deeds) if self.inputs.about is not None else []
        except Exception:  # noqa: BLE001 - not known then
            fields = []
        actions = []
        for n, deed in enumerate(deeds, 1):
            row = {k: v for k, v in deed.items() if k not in ("until", "field")}
            row["at"] = round(deed["at"] - (began or deed["at"]), 1)
            field = deed.get("field")
            if field:
                row["into"] = field.get("name") or field.get("role")
                if field.get("password"):
                    row["into"] = "a password field"
            actions.append({"n": n, **row})
        return {"schema": "opencode.card-handover/v1", "card": card.id, "kind": card.kind, "from": "user",
                "session": record.get("session"), "note": record.get("note"), "at": record["ts"],
                "held_seconds": round(record["ts"] - began, 1) if began else None, "opened_by": card.owner,
                "program": card.program, "url": now["url"], "title": now["title"], "size": list(card.size),
                **({"before": before} if before and before != now else {}), "actions": actions, "fields": fields}


def clamp_size(width, height):
    return (max(SMALLEST[0], min(LARGEST[0], width)), max(SMALLEST[1], min(LARGEST[1], height)))


def view_size(size):
    return {"size": {"width": size[0], "height": size[1]}, "by": "human-panel", "ts": time.time()}


def tail(path, size=600):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - size))
            return f.read(size).decode("utf-8", "replace").strip()
    except OSError:
        return ""
